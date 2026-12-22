"""Prices and the one persistent spending ledger, shared by synchronous calls and batches.

Money is *reserved* at its upper bound before anything is sent, then *settled* at the real cost when the answer is
in. A crash in between leaves the reservation standing, so the ledger can only ever overstate spending.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict


class BudgetError(RuntimeError):
    """A paid call was refused before being sent."""


class Price(BaseModel):
    """USD per million tokens at the synchronous rate, with multipliers on the input price."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: float
    output: float
    cache_read: float
    cache_write_5m: float = 1.25
    cache_write_1h: float = 2.0
    batch: float = 0.5
    us_inference: float = 1.1  # applies if the workspace is set to US-only inference
    max_prompt_tokens: int | None = None  # above this the listed prices no longer hold

    def cost(self, usage: Any, *, batch: bool) -> float:
        """Billed USD for a reply's ``usage``."""
        created, read = usage.cache_creation_input_tokens or 0, usage.cache_read_input_tokens or 0
        detail = getattr(usage, "cache_creation", None)
        hour = (detail.ephemeral_1h_input_tokens or 0) if detail else 0
        tokens_in = (usage.input_tokens + self.cache_read * read + self.cache_write_1h * hour
                     + self.cache_write_5m * (created - hour))
        usd = (tokens_in * self.input + usage.output_tokens * self.output) / 1e6
        usd *= self.batch if batch else 1.0
        return usd * (self.us_inference if getattr(usage, "inference_geo", None) == "us" else 1.0)

    def upper_bound(self, tokens_in: int, cacheable: int, max_tokens: int, *, batch: bool) -> float:
        """Most one request can cost: the cacheable part written at the dearer rate, and output at its cap."""
        if self.max_prompt_tokens and tokens_in > self.max_prompt_tokens:
            raise BudgetError(f"a prompt may exceed {self.max_prompt_tokens} tokens, where higher prices apply")
        weighted = tokens_in + (self.cache_write_1h - 1) * cacheable
        usd = (weighted * self.input + max_tokens * self.output) / 1e6
        return usd * self.us_inference * (self.batch if batch else 1.0)


class Ledger:
    """Append-only JSONL of reservations and settlements under one hard cap."""

    def __init__(self, path: str | Path, limit: float | None) -> None:
        self.path, self.limit = Path(path), limit

    def entries(self) -> dict[str, dict[str, Any]]:
        """Latest state of each entry id: ``usd`` is the reservation until it is settled."""
        state: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                event = json.loads(line)
                state[event["id"]] = {**state.get(event["id"], {}), **event}
        return state

    def committed_usd(self) -> float:
        """Settled costs plus outstanding reservations."""
        return sum(e["usd"] for e in self.entries().values())

    def reserve(self, entry_id: str, usd: float, **info: Any) -> None:
        """Set money aside or raise ``BudgetError``. Reserving an existing id again changes nothing."""
        if self.limit is None:
            raise BudgetError("api_budget.max_total_usd is null: refusing to make a paid call")
        with self._locked():
            entries = self.entries()
            if entry_id in entries:
                return
            committed = sum(e["usd"] for e in entries.values())
            if committed + usd > self.limit:
                raise BudgetError(f"${committed:.4f} is spent or reserved; this could cost ${usd:.4f} more, "
                                  f"over the ${self.limit:.2f} limit")
            self._append({"event": "reserve", "id": entry_id, "usd": usd, **info})

    def settle(self, entry_id: str, usd: float) -> None:
        """Replace a reservation by the real cost. Repeating it is harmless."""
        with self._locked():
            self._append({"event": "settle", "id": entry_id, "usd": usd})

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _append(self, event: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as out:
            out.write(json.dumps({**event, "at": datetime.now(UTC).isoformat()}, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
