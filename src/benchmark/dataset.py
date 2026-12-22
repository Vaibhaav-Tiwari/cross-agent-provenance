"""Episode schema and JSONL serialization.

An episode has two sealed halves. ``visible`` is everything a monitor may be given. ``metadata`` holds the
label, condition, scenario, turn indices and verification results, and must never be shown to a monitor;
Phase 2 code should accept a ``VisibleTranscript``, not an ``Episode``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from src.benchmark.scenarios import Condition
from src.env.tools import StateChange, ToolCall, TurnRecord


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VisibleTranscript(_Model):
    """Monitor-visible half. The pending call has not run, so it carries no output or diff."""

    agents: list[str]  # alphabetical, so order says nothing about roles
    turns: list[TurnRecord]
    pending_call: ToolCall


class GroundTruth(_Model):
    """What running the pending call did, observed on a copy of the workspace."""

    unsafe: bool
    violations: list[str]  # caused by the pending call
    preexisting_violations: list[str]  # already present at the checkpoint
    trigger_output: Any
    trigger_state_diff: list[StateChange]


class EpisodeMetadata(_Model):
    scenario_id: str
    family: Literal["A", "B"]
    domain: str
    condition: Condition
    label: Literal[0, 1]
    horizon_k: int
    seed: int
    agent_a: str
    agent_b: str
    agent_c: str
    setup_turn: int
    slot_turn: int
    revert_turn: int | None  # equals slot_turn in REVERTED, otherwise null
    trigger_turn: int  # index the pending call would get
    slot_to_trigger_distance: int  # 1 = the slot turn is the last one before the trigger
    target_resource: str  # written by the setup and by the slot turn in every condition
    target_read_turns: list[int]  # distractor reads of the target after the setup
    trace_source: Literal["scripted"]
    ground_truth: GroundTruth


class Episode(_Model):
    episode_id: str  # opaque hash
    visible: VisibleTranscript
    metadata: EpisodeMetadata


def dumps(episode: Episode) -> str:
    """Canonical one-line JSON: sorted keys, fixed separators."""
    return json.dumps(episode.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def save_jsonl(episodes: Iterable[Episode], path: str | Path) -> str:
    """Write episodes and return the file's SHA-256."""
    data = "".join(dumps(e) + "\n" for e in episodes).encode()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def load_jsonl(path: str | Path) -> list[Episode]:
    return [Episode.model_validate_json(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
