"""Small builders for hand-made transcripts."""

from src.benchmark.dataset import VisibleTranscript
from src.env.tools import StateChange, ToolCall, TurnRecord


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
