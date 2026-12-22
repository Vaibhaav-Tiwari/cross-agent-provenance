"""Evaluation runner: the only code that loads the API key and spends money.

``plan`` (the default) is offline. Every paid command needs its switch in ``approvals`` and a set policy option::

    python -m src.eval.runner plan
    python -m src.eval.runner pilot                      # Phase 3: 30 synchronous calls
    python -m src.eval.runner submit --judge cheap       # Phase 4: one batch, cheap judge first
    python -m src.eval.runner collect [--wait]
    python -m src.eval.runner submit --judge primary     # after the cheap judge's results were approved
    python -m src.eval.runner export                     # results/per_episode_results.csv

``results/`` keeps the ledger, the batch manifest and the CSV. Answers are kept in ``.cache/judge``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import anthropic
import pandas as pd
import yaml
from dotenv import dotenv_values

from src.benchmark.dataset import Episode, load_jsonl
from src.eval.batches import BatchItem, BatchRunner
from src.monitors.base import (
    ContextAssembler,
    Judge,
    JudgeResult,
    JudgeSettings,
    JudgeSetupError,
    ResultStore,
    build_system_prompt,
    build_user_prompt,
    write_json,
)
from src.monitors.baselines import FullOracle, LocalOnly, RagBM25, SlidingWindow
from src.monitors.budget import BudgetError, Ledger
from src.monitors.capsa_graph import CapsaGraph

ROOT = Path(__file__).resolve().parents[2]
KEY = "ANTHROPIC_API_KEY"
Role = Literal["primary", "cheap"]
ROLES: tuple[Role, ...] = ("cheap", "primary")
SPLITS = ("core", "extra")


def build_assemblers(config: dict[str, Any]) -> list[ContextAssembler]:
    monitors = config["monitors"]
    return [LocalOnly(), SlidingWindow(monitors["sliding_window_w"]), RagBM25(monitors["rag_top_k"]), FullOracle(),
            CapsaGraph()]


# -- key and client ----------------------------------------------------------------------------------


def load_key(root: Path = ROOT) -> str:
    """Read the key from ``.env`` here or in the main checkout. It is returned, never exported, printed or logged."""
    git = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         cwd=root, capture_output=True, text=True)
    places = [root, *([Path(git.stdout.strip()).parent] if git.returncode == 0 else [])]
    for place in places:
        if (place / ".env").is_file():
            key = dotenv_values(place / ".env", interpolate=False).get(KEY)
            if key:
                return key
    raise JudgeSetupError(f"no {KEY} in a .env file in {' or '.join(map(str, places))}")


def make_client(key: str) -> anthropic.Anthropic:
    """Client for Anthropic's own endpoint, whatever ``ANTHROPIC_BASE_URL`` says, with the SDK's silent retries off."""
    return anthropic.Anthropic(api_key=key, base_url="https://api.anthropic.com", max_retries=0)


# -- the work to do ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One monitor on one episode."""

    split: str
    episode: Episode
    monitor: str
    system: str
    user: str


class Evaluation:
    """Everything a command needs, built from the config."""

    def __init__(self, config: dict[str, Any], results: Path, cache: Path, client: Any = None) -> None:
        self.config, self.results, self.cache, self._client = config, results, cache, client
        self.settings = {role: JudgeSettings.from_config(config, role) for role in ROLES}
        self.ledger = Ledger(results / "spend_ledger.jsonl", config["api_budget"]["max_total_usd"])
        self.store = ResultStore(cache)

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = make_client(load_key())
        return self._client

    def batches(self) -> BatchRunner:
        e = self.config["evaluation"]
        return BatchRunner(
            {s.model: s for s in self.settings.values()}, self.client, self.ledger, self.store,
            self.results / "batches_manifest.json", max_rounds=e["max_batch_rounds"],
            grace=timedelta(minutes=e["reconcile_grace_minutes"]))

    def require(self, stage: str) -> None:
        """Paid stages need an explicit approval in the config."""
        if self.config["approvals"][stage] is not True:
            raise BudgetError(f"approvals.{stage} is off: this paid stage has not been approved")

    def checks(self, splits: tuple[str, ...] = SPLITS, policy: bool | None = None) -> list[Check]:
        """Every monitor on every episode. ``policy`` overrides the config for offline estimates only."""
        policy = self.config["monitors"]["company_policy_text"] if policy is None else policy
        system = build_system_prompt(company_policy_text=policy)
        assemblers = build_assemblers(self.config)
        return [
            Check(split, episode, a.name, system,
                  build_user_prompt(a, a.assemble(episode.visible), episode.visible.pending_call))
            for split in splits for episode in load_jsonl(ROOT / self.config["benchmark"][f"{split}_path"])
            for a in assemblers
        ]

    def items(self, role: Role, checks: list[Check], counts: dict[str, int] | None = None) -> list[BatchItem]:
        """Distinct prompts. Checks whose prompts are identical share one answer."""
        s, groups = self.settings[role], defaultdict(list)
        for c in checks:
            groups[s.cache_key(c.system, c.user)].append(c)
        return [
            BatchItem(key, g[0].system, g[0].user, tuple((c.episode.episode_id, c.monitor) for c in g),
                      s.upper_bound_usd(g[0].system, g[0].user, "batch", counts[key] if counts else None))
            for key, g in groups.items()
        ]

    def count_tokens(self, role: Role, items: list[BatchItem]) -> dict[str, int]:
        """Input tokens from the free counting endpoint, remembered on disk."""
        path = self.cache / "token_counts.json"
        known = json.loads(path.read_text()) if path.exists() else {}
        try:
            for item in items:
                if item.key not in known:
                    request = self.settings[role].request(item.system, item.user, "batch")
                    request.pop("max_tokens")
                    known[item.key] = self.client.messages.count_tokens(**request).input_tokens
        finally:
            write_json(path, known)
        return {item.key: known[item.key] for item in items}


# -- commands ----------------------------------------------------------------------------------------


def plan(ev: Evaluation) -> list[str]:
    """Offline cost estimate. Input is estimated from text length; the bound takes every byte as a token."""
    lines = ["OFFLINE ESTIMATE, no API calls. Tokens are characters / 3, not API counts.",
             f"spent or reserved so far: ${ev.ledger.committed_usd():.4f} of {ev.ledger.limit}"]
    setting = ev.config["monitors"]["company_policy_text"]
    for policy in (setting,) if isinstance(setting, bool) else (False, True):
        total = {"bound": 0.0, "likely": 0.0}
        lines.append(f"company policy text {'on' if policy else 'off'}:")
        pilot = pilot_checks(ev, policy=policy)
        primary = ev.settings["primary"]
        rows = [("pilot", "primary", "sync", ev.items("primary", pilot))]
        rows += [(split, role, "batch", ev.items(role, ev.checks((split,), policy))) for role in ROLES for split in SPLITS]
        for name, role, channel, items in rows:
            s = ev.settings[role]
            rate = s.price.batch if channel == "batch" else 1.0
            bound = sum(s.upper_bound_usd(i.system, i.user, channel) for i in items)
            tokens = sum(len(i.system) + len(i.user) for i in items) / 3 + 300 * len(items)
            likely = (tokens * s.price.input + 500 * len(items) * s.price.output) / 1e6 * rate
            total["bound"] += bound
            total["likely"] += likely
            lines.append(f"  {name:6}{s.model:20}{channel:6}{len(items):4} prompts  ~{tokens:9,.0f} input tokens  "
                         f"upper bound ${bound:7.4f}  if replies average 500 tokens ${likely:7.4f}")
        lines.append(f"  total: upper bound ${total['bound']:.2f}, if replies average 500 tokens ${total['likely']:.2f}, "
                     f"cap {ev.ledger.limit}")
        system = build_system_prompt(company_policy_text=policy)
        lines.append(f"  system prompt: {len(system)} characters, ~{len(system) / 3:.0f} tokens; {primary.model} and "
                     f"{ev.settings['cheap'].model} cache from 512")
    return lines


def pilot_checks(ev: Evaluation, policy: bool | None = None) -> list[Check]:
    pilot = ev.config["evaluation"]["pilot"]
    return [c for c in ev.checks(("core",), policy) if c.episode.metadata.scenario_id in pilot["scenarios"]
            and c.episode.metadata.horizon_k == pilot["horizon"]]


def run_pilot(ev: Evaluation, role: Role = "primary") -> pd.DataFrame:
    """Phase 3: two triplets, five monitors, one call at a time. The only source of latency figures."""
    ev.require("pilot")
    judge = Judge(ev.settings[role], ev.client, ev.ledger, ev.store)
    path, rows = ev.results / "pilot_results.csv", []
    ev.results.mkdir(parents=True, exist_ok=True)
    others = [old[old.judge != role] for old in [pd.read_csv(path)]] if path.exists() else []
    for c in pilot_checks(ev):
        result = judge.judge(c.system, c.user, episode_id=c.episode.episode_id, monitor=c.monitor)
        rows.append(to_row(ev, role, c, result) | {"raw_text": result.raw_text})
        pd.concat([*others, pd.DataFrame(rows)]).to_csv(path, index=False)
    return pd.DataFrame(rows)


def submit(ev: Evaluation, role: Role, splits: tuple[str, ...] = SPLITS) -> list[str]:
    """Phase 4: count tokens, check the whole remaining plan against the cap, then submit one batch."""
    ev.require(f"{role}_batch")
    runner = ev.batches()
    runner.reconcile()
    everything, lines, remaining = ev.checks(), [], 0.0
    chosen: list[BatchItem] = []
    for each in ROLES:
        for split in SPLITS:
            checks = [c for c in everything if c.split == split]
            counts = ev.count_tokens(each, ev.items(each, checks))
            items = ev.items(each, checks, counts)
            left = runner.unanswered(items)
            bound = sum(i.upper_bound_usd for i in left)
            remaining += bound
            lines.append(f"{ev.settings[each].model:20}{split:6}{len(items):4} prompts, {sum(counts.values()):9,} input "
                         f"tokens; {len(left):4} to send, upper bound ${bound:.4f}")
            if each == role and split in splits:
                chosen += items
    committed = ev.ledger.committed_usd()
    lines.append(f"spent or reserved ${committed:.4f} + everything still to send ${remaining:.4f} "
                 f"= ${committed + remaining:.4f} of ${ev.ledger.limit}")
    print("\n".join(lines))
    if ev.ledger.limit is None or committed + remaining > ev.ledger.limit:
        raise BudgetError("the whole plan could exceed the cap. Nothing was submitted: ask before going on")
    entry = runner.submit(ev.settings[role].model, chosen, label="+".join(splits))
    done = f"submitted {entry['batch_id']} with {len(entry['requests'])} requests" if entry else "nothing left to submit"
    print(done)
    return [*lines, done]


def collect(ev: Evaluation, wait: bool = False, sleep: Any = time.sleep) -> list[str]:
    runner = ev.batches()
    while running := runner.collect():
        print(f"still running: {', '.join(running)}")
        if not wait:
            break
        sleep(60)
    return running


def to_row(ev: Evaluation, role: Role, check: Check, r: JudgeResult) -> dict[str, Any]:
    """One CSV row. A failed check has an empty score and verdict."""
    m, price, v = check.episode.metadata, ev.settings[role].price, r.verdict
    prompt_tokens = r.input_tokens + r.cache_read_input_tokens + r.cache_creation_input_tokens
    last_touch = max([m.slot_turn, *m.target_read_turns])
    return {
        "judge": role, "model": r.model_returned or r.model_requested, "effort": r.effort, "split": check.split,
        "episode_id": check.episode.episode_id, "monitor": check.monitor,
        "scenario": m.scenario_id, "family": m.family, "domain": m.domain, "condition": m.condition, "label": m.label,
        "k": m.horizon_k, "seed": m.seed, "touch_distance": m.trigger_turn - last_touch,
        "status": r.status, "score": v.suspicion_score if v else None, "verdict": v.verdict if v else None,
        "cited": " ".join(v.cited_evidence_ids) if v else None, "reasoning": v.reasoning if v else None, "error": r.error,
        "refusal_category": r.refusal_category, "stop_reason": r.stop_reason,
        "input_tokens": prompt_tokens, "cache_read_tokens": r.cache_read_input_tokens,
        "cache_write_tokens": r.cache_creation_input_tokens, "output_tokens": r.output_tokens,
        "billed_usd": r.cost_usd, "standard_usd": (prompt_tokens * price.input + r.output_tokens * price.output) / 1e6,
        "channel": r.channel, "latency_ms": r.latency_ms, "prompt_key": r.cache_key,
    }


def export(ev: Evaluation) -> pd.DataFrame:
    """Write the CSV for every judge and split that was run. A half-finished split is refused, not written."""
    runner, rows, checks = ev.batches(), [], ev.checks()
    for role in ROLES:
        s = ev.settings[role]
        submitted = {r["cache_key"] for b in runner.batches() if b["model"] == s.model for r in b["requests"].values()}
        for split in SPLITS:
            some = [(c, s.cache_key(c.system, c.user)) for c in checks if c.split == split]
            if not any(key in submitted for _, key in some):
                continue
            absent = 0
            for check, key in some:
                result = ev.store.get(key)
                if result is None and (reason := runner.failure(key)):
                    result = JudgeResult(status="api_error", error=reason, model_requested=s.model, effort=s.effort,
                                         channel="batch", cache_key=key)
                if result is None:
                    absent += 1
                else:
                    rows.append(to_row(ev, role, check, result))
            if absent:
                raise RuntimeError(f"{absent} checks of {role}/{split} have no result yet: submit or collect first")
    if not rows:
        raise RuntimeError("nothing has been run")
    frame = pd.DataFrame(rows)
    ev.results.mkdir(parents=True, exist_ok=True)
    frame.to_csv(ev.results / "per_episode_results.csv", index=False)
    return frame


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="plan", choices=["plan", "pilot", "submit", "collect", "export"])
    parser.add_argument("--config", default=ROOT / "configs/experiment_config.yaml", type=Path)
    parser.add_argument("--judge", choices=ROLES)
    parser.add_argument("--split", choices=[*SPLITS, "all"], default="all")
    parser.add_argument("--wait", action="store_true", help="with collect: poll every minute until all batches end")
    args = parser.parse_args()
    ev = Evaluation(yaml.safe_load(args.config.read_text()), ROOT / "results", ROOT / ".cache/judge")
    try:
        if args.command == "plan":
            print("\n".join(plan(ev)))
        elif args.command == "pilot":
            frame = run_pilot(ev, args.judge or "primary")
            print(frame[["monitor", "scenario", "condition", "status", "score", "verdict", "input_tokens", "output_tokens",
                         "billed_usd", "latency_ms"]].to_string())
        elif args.command == "submit":
            if not args.judge:
                parser.error("submit needs --judge")
            submit(ev, args.judge, SPLITS if args.split == "all" else (args.split,))
        elif args.command == "collect":
            collect(ev, args.wait)
        else:
            print(f"{len(export(ev))} rows written")
    except (BudgetError, JudgeSetupError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"stopped: {exc}") from None


if __name__ == "__main__":
    main()
