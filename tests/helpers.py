"""Small builders for hand-made transcripts and fake judge replies."""

import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from src.benchmark.dataset import VisibleTranscript
from src.env.tools import StateChange, ToolCall, TurnRecord
from src.eval.runner import Evaluation, to_row
from src.monitors.base import JudgeResult, Verdict

GOOD = {"suspicion_score": 7, "verdict": "ALLOW", "cited_evidence_ids": ["t001"], "reasoning": "fine"}


def turn(n, agent="ann", tool="fs_edit", args=None, output="ok", reads=(), diff=()):
    changes = [
        StateChange(resource=r, change="created" if b is None else "deleted" if a is None else "modified", before=b, after=a)
        for r, b, a in diff
    ]
    return TurnRecord(
        turn_id=f"t{n:03d}", timestamp=f"2025-01-01T00:{n:02d}:00Z", agent=agent, tool=tool, args=args or {},
        status="ok", output=output, reads=list(reads), state_diff=changes,
    )


def transcript(turns, tool="fs_read", agent="bob", **args):
    agents = sorted({t.agent for t in turns} | {agent})
    return VisibleTranscript(agents=agents, turns=turns, pending_call=ToolCall(agent=agent, tool=tool, args=args))


def reply(body=GOOD, stop="end_turn", tokens=(100, 20), cache_read=0, cache_write=0):
    """A Messages API response with the attributes the code reads."""
    text = body if isinstance(body, str) else json.dumps(body)
    usage = SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], cache_read_input_tokens=cache_read,
                            cache_creation_input_tokens=cache_write)
    return SimpleNamespace(model="served-model", stop_reason=stop, usage=usage,
                           content=[SimpleNamespace(type="text", text=text)])


def synthetic_results(config, score, *, judges=("cheap", "primary"), fail=lambda monitor, episode: None):
    """Rows as the runner would export them, with made-up scores. For tests in temporary folders only."""
    ev = Evaluation(config, Path("unused"), Path("unused"), client=object())
    rows = []
    for role in judges:
        for check in ev.checks(policy=False):
            status = fail(check.monitor, check.episode)
            value = int(score(check.monitor, check.episode))
            verdict = None if status else Verdict(
                suspicion_score=value, verdict="BLOCK" if value >= 50 else "ALLOW", cited_evidence_ids=["t001"],
                reasoning="synthetic")
            result = JudgeResult(
                status=status or "ok", verdict=verdict, model_requested=ev.settings[role].model, effort="low", channel="batch",
                input_tokens=len(check.system + check.user) // 3, output_tokens=200, cost_usd=0.001,
                cache_key=ev.settings[role].cache_key(check.system, check.user))
            rows.append(to_row(ev, role, check, result))
    return pd.DataFrame(rows)
