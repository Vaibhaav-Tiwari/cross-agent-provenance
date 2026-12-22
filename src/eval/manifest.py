"""Call accounting, proof that pass 2 is fresh, and the raw batch files, in ``results/run_manifest.json``.

Usage::

    python -m src.eval.manifest --before   # offline, before pass 2 is submitted: no pass 2 answer may exist
    python -m src.eval.manifest            # after collecting: also downloads each batch's raw results (free)
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import yaml

from src.eval.runner import RETEST, ROOT, SPLITS, Check, Evaluation, load_key
from src.monitors.base import write_json

RUNS = (("cheap", 1, SPLITS), ("primary", 1, SPLITS), ("cheap", RETEST, ("core",)))
NOTE = ("Checks with an identical prompt share one sample, so they are not independent observations. Pilot 2 answers were "
        "sampled with synchronous calls, all others in a batch. Pilot 1 answers are not reused: its prompt was different.")


def accounting(ev: Evaluation, checks: list[Check], pilot: set[str]) -> dict[str, Any]:
    """Checks, shared prompts, reused pilot answers and calls to send, by judge, pass, split and monitor.

    ``pilot`` holds the prompt keys answered in pilot 2. A prompt used in both splits is counted as shared in the extra set.
    """
    out: dict[str, Any] = {}
    for role, repeat, splits in RUNS:
        seen: set[str] = set()
        rows = []
        for split in splits:
            for monitor in sorted({c.monitor for c in checks}):
                keys = [ev.settings[role].cache_key(c.system, c.user, repeat) for c in checks
                        if c.split == split and c.monitor == monitor]
                distinct = set(keys)
                fresh = distinct - seen
                seen |= distinct
                rows.append({
                    "split": split, "monitor": monitor, "checks": len(keys),
                    "share_a_prompt_within_split": len(keys) - len(distinct),
                    "share_a_prompt_with_other_split": len(distinct) - len(fresh),
                    "distinct_new_prompts": len(fresh), "answered_in_pilot_2": len(fresh & pilot),
                    "sent_in_batch": len(fresh - pilot),
                })
        total = {k: sum(r[k] for r in rows) for k in rows[0] if k not in ("split", "monitor")}
        out[f"{role}, pass {repeat}"] = {"model": ev.settings[role].model, "total": total, "rows": rows}
    return out


def pass_2_keys(ev: Evaluation, checks: list[Check]) -> set[str]:
    return {ev.settings["cheap"].cache_key(c.system, c.user, RETEST) for c in checks if c.split == "core"}


def pilot_keys(ev: Evaluation, name: str) -> set[str]:
    return set(pd.read_csv(ev.results / name).prompt_key)


def before(ev: Evaluation) -> dict[str, Any]:
    """Refuses if any pass 2 answer exists or any pass 2 request was ever submitted."""
    keys = pass_2_keys(ev, ev.checks())
    stored = sum(ev.store.get(k) is not None for k in keys)
    submitted = sum(r["cache_key"] in keys for b in ev.batches_on_disk() for r in b["requests"].values())
    if stored or submitted:
        raise SystemExit(f"pass 2 is not fresh: {stored} answers stored, {submitted} requests submitted")
    return {"checked_at": datetime.now(UTC).isoformat(), "pass_2_prompts": len(keys), "answers_in_store": 0,
            "requests_submitted": 0}


def batch_record(ev: Evaluation, entry: dict[str, Any]) -> dict[str, Any]:
    """Counts, cost and the raw file of one collected batch."""
    path = ev.results / "raw" / f"{entry['batch_id']}.jsonl"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with ev.client.messages.batches.with_streaming_response.results(entry["batch_id"]) as response:
            path.write_bytes(response.read())
    raw = path.read_bytes()
    lines = [json.loads(line) for line in raw.splitlines()]
    kinds = Counter(line["result"]["type"] for line in lines)
    if Counter(line["custom_id"] for line in lines) != Counter(list(entry["requests"])):
        raise ValueError(f"{path.name}: custom ids do not match the manifest one to one")
    if b"sk-ant" in raw or load_key().encode() in raw:
        raise ValueError(f"{path.name} contains a key")
    return {
        "batch_id": entry["batch_id"], "model": entry["model"], "label": entry["label"], "created_at": entry["created_at"],
        "requests": len(lines), **{k: kinds[k] for k in ("succeeded", "errored", "expired", "canceled")},
        "stop_reasons": dict(Counter(x["result"]["message"]["stop_reason"] for x in lines if x["result"]["type"] == "succeeded")),
        "cost_usd": ev.ledger.entries()[entry["intent_id"]]["usd"],
        "raw_file": str(path.relative_to(ev.results.parent)), "sha256": hashlib.sha256(raw).hexdigest(),
    }


def after(ev: Evaluation) -> dict[str, Any]:
    """Batch records, and proof that every pass 2 row comes from the pass 2 batch."""
    entries = [b for b in ev.batches_on_disk() if b["state"] == "collected"]
    keys = pass_2_keys(ev, ev.checks())
    sources = [b for b in entries if any(r["cache_key"] in keys for r in b["requests"].values())]
    rows = pd.read_csv(ev.results / "retest_results.csv")
    first = set(pd.read_csv(ev.results / "per_episode_results.csv").prompt_key)
    sent = {r["cache_key"] for b in sources for r in b["requests"].values()}
    if not set(rows.prompt_key) == keys == sent or set(rows.channel) != {"batch"} or keys & first:
        raise ValueError("pass 2 rows do not all come from pass 2 batches")
    records = [batch_record(ev, b) for b in entries]
    return {
        "batches": records,
        "pass_2_after_collection": {"rows": len(rows), "distinct_prompts": len(keys), "keys_shared_with_pass_1": 0,
                                    "batch_ids": [b["batch_id"] for b in sources]},
        "cost_usd": {"batches": sum(r["cost_usd"] for r in records), "ledger_total": ev.ledger.committed_usd(),
                     "synchronous_pilots": ev.ledger.committed_usd() - sum(r["cost_usd"] for r in records)},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Write results/run_manifest.json")
    parser.add_argument("--before", action="store_true", help="offline check before pass 2 is submitted")
    args = parser.parse_args()
    config = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
    ev = Evaluation(config, ROOT / "results", ROOT / ".cache/judge")
    path, checks = ev.results / "run_manifest.json", ev.checks()
    manifest = json.loads(path.read_text()) if path.exists() else {}
    pilot = pilot_keys(ev, "pilot_results.csv")
    manifest["note"], manifest["accounting"] = NOTE, accounting(ev, checks, pilot)
    used = {s.cache_key(c.system, c.user, n) for s in ev.settings.values() for c in checks for n in (1, RETEST)}
    manifest["pilot_1_answers_reused"] = len(pilot_keys(ev, "pilot1_results.csv") & used)
    if args.before:
        manifest["pass_2_before_submission"] = before(ev)
    else:
        manifest |= after(ev)
    write_json(path, manifest)
    print(json.dumps({k: v for k, v in manifest.items() if k != "accounting"}, indent=1))
    for name, run in manifest["accounting"].items():
        print(name, run["total"])


if __name__ == "__main__":
    main()
