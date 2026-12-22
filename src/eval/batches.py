"""Message Batches with crash recovery.

The API documents no duplicate protection for creating a batch, so a crash around submission could pay twice. Order:

1. reserve the batch's upper bound in the ledger;
2. write an *intent* with its custom ids to the manifest;
3. create the batch;
4. record the batch id.

After a crash between 2 and 4 the intent has no batch id. ``reconcile`` then looks through the account's batches.
A listed batch shows its creation time and request count but not its custom ids, so those only narrow the search;
a match is confirmed from the custom ids in its results, which exist once it has ended. Custom ids are unique to one
intent. Nothing is submitted while an intent is unresolved.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic

from src.monitors.base import (
    JudgeResult,
    JudgeSettings,
    JudgeSetupError,
    ResultStore,
    describe_error,
    read_reply,
    write_json,
)
from src.monitors.budget import Ledger

CLOCK_SKEW = timedelta(minutes=5)


class UnresolvedBatchError(RuntimeError):
    """A batch may or may not exist. Nothing may be submitted until this is settled."""


@dataclass(frozen=True)
class BatchItem:
    """One distinct prompt and the checks that use it."""

    key: str
    system: str
    user: str
    used_by: tuple[tuple[str, str], ...]  # (episode id, monitor)
    upper_bound_usd: float


def merge(items: list[BatchItem]) -> list[BatchItem]:
    """One item per prompt. A prompt that occurs in both the core and the extra set must not be sent twice."""
    merged: dict[str, BatchItem] = {}
    for item in items:
        known = merged.get(item.key)
        merged[item.key] = replace(known, used_by=known.used_by + item.used_by) if known else item
    return list(merged.values())


class BatchRunner:
    """Submits, recovers and collects batches. State lives in the manifest, the ledger and the result store."""

    def __init__(
        self, settings: Mapping[str, JudgeSettings], client: Any, ledger: Ledger, store: ResultStore,
        manifest: str | Path, *, max_rounds: int, grace: timedelta, now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """``settings`` maps model id to judge settings."""
        self.settings, self.client, self.ledger, self.store = settings, client, ledger, store
        self.manifest, self.max_rounds, self.grace, self._now = Path(manifest), max_rounds, grace, now

    def batches(self) -> list[dict[str, Any]]:
        if not self.manifest.exists():
            return []
        return json.loads(self.manifest.read_text(encoding="utf-8"))["batches"]

    def unanswered(self, items: list[BatchItem]) -> list[BatchItem]:
        """Items with no stored answer, not in flight, and with submissions left."""
        in_flight, rounds = set(), Counter()
        for batch in self.batches():
            keys = [r["cache_key"] for r in batch["requests"].values()]
            if batch["state"] in ("intended", "submitted"):
                in_flight.update(keys)
            if batch["state"] in ("submitted", "collected"):
                rounds.update(keys)
        return [i for i in items if i.key not in in_flight and rounds[i.key] < self.max_rounds
                and self.store.get(i.key) is None]

    def failure(self, key: str) -> str | None:
        """Last reason a request came back without an answer, if it did."""
        for batch in reversed(self.batches()):
            for custom_id, request in batch["requests"].items():
                if request["cache_key"] == key and custom_id in batch.get("unanswered", {}):
                    return batch["unanswered"][custom_id]
        return None

    # -- submit ------------------------------------------------------------------------------------

    def submit(self, model: str, items: list[BatchItem], label: str) -> dict[str, Any] | None:
        """Submit everything still unanswered as one batch. Returns its manifest entry, or None if nothing is left."""
        with self._locked():
            self._reconcile()
            pending = merge(self.unanswered(items))
            if not pending:
                return None
            settings, intent = self.settings[model], uuid.uuid4().hex
            requests, payload = {}, []
            for item in pending:
                # Opaque on purpose: says nothing about episode, monitor or condition.
                custom_id = hashlib.sha256(f"{intent}:{item.key}".encode()).hexdigest()[:40]
                requests[custom_id] = {
                    "cache_key": item.key, "upper_bound_usd": item.upper_bound_usd,
                    "used_by": [{"episode_id": e, "monitor": m} for e, m in item.used_by],
                }
                payload.append({"custom_id": custom_id, "params": settings.request(item.system, item.user, "batch")})
            entry = {
                "intent_id": intent, "label": label, "model": model, "effort": settings.effort, "state": "intended",
                "batch_id": None, "created_at": self._now().isoformat(), "requests": requests,
            }
            bound = sum(i.upper_bound_usd for i in pending)
            self.ledger.reserve(intent, bound, kind="batch", model=model, label=label, requests=len(pending))
            self._save(entry)
            try:
                batch = self.client.messages.batches.create(requests=payload)
            except anthropic.APIStatusError as exc:
                if exc.status_code >= 500 or exc.status_code in (408, 409):
                    raise self._unconfirmed(entry, describe_error(exc, self.client)) from None
                self._save(entry | {"state": "rejected"})
                self.ledger.settle(intent, 0.0)
                raise JudgeSetupError(describe_error(exc, self.client)) from None
            except anthropic.APIConnectionError as exc:
                raise self._unconfirmed(entry, describe_error(exc, self.client)) from None
            entry |= {"state": "submitted", "batch_id": batch.id}
            self._save(entry)
            return entry

    def _unconfirmed(self, entry: dict[str, Any], why: str) -> UnresolvedBatchError:
        return UnresolvedBatchError(f"no confirmation for the batch of intent {entry['intent_id']} ({why}); "
                                    "its budget stays reserved. Run again later to look for it in the account")

    # -- recover -----------------------------------------------------------------------------------

    def reconcile(self) -> None:
        """Settle every intent without a batch id, or raise ``UnresolvedBatchError``."""
        with self._locked():
            self._reconcile()

    def _reconcile(self) -> None:
        batches = self.batches()
        known = {b["intent_id"] for b in batches}
        for entry_id, entry in self.ledger.entries().items():
            # Crash between steps 1 and 2: without an intent, nothing was sent.
            if entry.get("kind") == "batch" and entry["event"] == "reserve" and entry_id not in known:
                self.ledger.settle(entry_id, 0.0)
        for batch in batches:
            if batch["state"] == "intended":
                self._find(batch)
            elif batch["state"] == "rejected":
                self.ledger.settle(batch["intent_id"], 0.0)

    def _find(self, entry: dict[str, Any]) -> None:
        created = datetime.fromisoformat(entry["created_at"])
        taken = {b["batch_id"] for b in self.batches()}
        for batch in self.client.messages.batches.list(limit=100):  # most recent first
            if batch.created_at < created - CLOCK_SKEW:
                break
            counts = batch.request_counts
            total = counts.processing + counts.succeeded + counts.errored + counts.canceled + counts.expired
            if batch.id in taken or total != len(entry["requests"]):
                continue
            if batch.processing_status != "ended":
                raise UnresolvedBatchError(f"batch {batch.id} may belong to intent {entry['intent_id']}; "
                                           "its ids can only be checked once it has ended. Run again then")
            if {r.custom_id for r in self.client.messages.batches.results(batch.id)} == set(entry["requests"]):
                self._save(entry | {"state": "submitted", "batch_id": batch.id})
                return
        if self._now() - created < self.grace:
            raise UnresolvedBatchError(f"no batch found yet for intent {entry['intent_id']}; "
                                       f"wait until {self.grace} after its creation before submitting again")
        self._save(entry | {"state": "not_created"})
        self.ledger.settle(entry["intent_id"], 0.0)

    # -- collect -----------------------------------------------------------------------------------

    def collect(self) -> list[str]:
        """Store the results of every ended batch. Safe to repeat. Returns ids of batches still running."""
        with self._locked():
            self._reconcile()
            running, invalid = [], []
            for entry in self.batches():
                if entry["state"] != "submitted":
                    continue
                if self.client.messages.batches.retrieve(entry["batch_id"]).processing_status != "ended":
                    running.append(entry["batch_id"])
                    continue
                invalid += self._collect(entry)
        if invalid:
            raise JudgeSetupError(f"{len(invalid)} batch requests were rejected as invalid, for example: {invalid[0]}")
        return running

    def _collect(self, entry: dict[str, Any]) -> list[str]:
        price = self.settings[entry["model"]].price
        results = {r.custom_id: r.result for r in self.client.messages.batches.results(entry["batch_id"])}  # any order
        if unknown := results.keys() - entry["requests"].keys():
            raise UnresolvedBatchError(f"batch {entry['batch_id']} has {len(unknown)} results that were never requested")
        cost, unanswered, invalid = 0.0, {}, []
        for custom_id, request in entry["requests"].items():
            result = results.get(custom_id)
            if result is None:
                unanswered[custom_id] = "missing from the batch results"
                cost += request["upper_bound_usd"]  # unexplained, so assume it was billed
            elif result.type == "succeeded":
                one = price.cost(result.message.usage, batch=True)
                cost += one
                if self.store.get(request["cache_key"]) is None:
                    answer = JudgeResult(
                        model_requested=entry["model"], effort=entry["effort"], channel="batch", cost_usd=one,
                        cache_key=request["cache_key"], **read_reply(result.message))
                    self.store.put(answer, request["used_by"])
                    self.store.log(answer, request["used_by"], cost=one)
            else:  # errored, canceled, expired: never billed
                reason = result.type
                if result.type == "errored":
                    error = result.error.error
                    reason = f"errored: {error.type}: {error.message}"
                    if error.type == "invalid_request_error":
                        invalid.append(reason)
                unanswered[custom_id] = reason
        self.ledger.settle(entry["intent_id"], cost)
        self._save(entry | {"state": "collected", "cost_usd": cost, "unanswered": unanswered})
        return invalid

    # -- state -------------------------------------------------------------------------------------

    def _save(self, entry: dict[str, Any]) -> None:
        batches = [b for b in self.batches() if b["intent_id"] != entry["intent_id"]]
        batches = sorted([*batches, entry], key=lambda b: b["created_at"])
        write_json(self.manifest, {"batches": batches})

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """One process at a time may submit or collect."""
        self.manifest.parent.mkdir(parents=True, exist_ok=True)
        with self.manifest.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
