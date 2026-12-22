"""Evaluation runner: the only code that loads the API key and spends money.

``plan`` (the default) is offline. Every paid command needs its switch in ``approvals`` and a set policy option::

    python -m src.eval.runner plan
    python -m src.eval.runner pilot --dry-run            # what the pilot would send; no network
    python -m src.eval.runner pilot                      # Phase 3: 30 checks per judge, synchronous
    python -m src.eval.runner submit --judge cheap       # Phase 4: one batch, cheap judge first
    python -m src.eval.runner collect [--wait]
    python -m src.eval.runner submit --retest            # second cheap-judge pass over the core
    python -m src.eval.runner submit --judge primary     # after the cheap judge's results were approved
    python -m src.eval.runner export                     # results/per_episode_results.csv, retest_results.csv

``results/`` keeps the ledger, the batch manifest and the CSVs. Answers are kept in ``.cache/judge``.

Pass 1 is the headline result, fixed before any run. The retest (pass 2) goes to a separate file and is used only to
measure agreement; the passes are never averaged or chosen between.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from collections import Counter, defaultdict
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
    Channel,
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
PILOT_ROLES: tuple[Role, ...] = ("primary", "cheap")  # order of the pilot
SPLITS = ("core", "extra")
RETEST = 2  # number of the test-retest pass


@dataclass(frozen=True)
class Job:
    """One batch-sized piece of the plan."""

    role: Role
    split: str
    repeat: int = 1

    @property
    def label(self) -> str:
        return self.split if self.repeat == 1 else f"{self.split}, pass {self.repeat}"


JOBS = (Job("cheap", "core"), Job("cheap", "extra"), Job("cheap", "core", RETEST), Job("primary", "core"),
        Job("primary", "extra"))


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

    def batches_on_disk(self) -> list[dict[str, Any]]:
        """The batch manifest, without needing a client."""
        path = self.results / "batches_manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))["batches"] if path.exists() else []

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

    def items(self, role: Role, checks: list[Check], counts: dict[str, int] | None = None, repeat: int = 1,
              channel: Channel = "batch") -> list[BatchItem]:
        """Distinct prompts. Within a pass, checks whose prompts are identical share one answer."""
        s, groups = self.settings[role], defaultdict(list)
        for c in checks:
            groups[s.cache_key(c.system, c.user)].append(c)
        return [
            BatchItem(s.cache_key(g[0].system, g[0].user, repeat), g[0].system, g[0].user,
                      tuple((c.episode.episode_id, c.monitor) for c in g),
                      s.upper_bound_usd(g[0].system, g[0].user, channel, counts[first] if counts else None))
            for first, g in groups.items()
        ]

    def count_tokens(self, role: Role, items: list[BatchItem]) -> dict[str, int]:
        """Input tokens of pass-1 items from the free counting endpoint, remembered on disk."""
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
        rows = [("pilot", role, "sync", ev.items(role, pilot)) for role in PILOT_ROLES]
        rows += [(j.label, j.role, "batch", ev.items(j.role, ev.checks((j.split,), policy), repeat=j.repeat)) for j in JOBS]
        for name, role, channel, items in rows:
            s = ev.settings[role]
            rate = s.price.batch if channel == "batch" else 1.0
            bound = sum(s.upper_bound_usd(i.system, i.user, channel) for i in items)
            tokens = sum(len(i.system) + len(i.user) for i in items) / 3 + 300 * len(items)
            likely = (tokens * s.price.input + 500 * len(items) * s.price.output) / 1e6 * rate
            total["bound"] += bound
            total["likely"] += likely
            lines.append(f"  {name:14}{s.model:20}{channel:6}{len(items):4} prompts  ~{tokens:9,.0f} input tokens  "
                         f"upper bound ${bound:7.4f}  if replies average 500 tokens ${likely:7.4f}")
        lines.append(f"  total: upper bound ${total['bound']:.2f}, if replies average 500 tokens ${total['likely']:.2f}, "
                     f"cap {ev.ledger.limit}")
        system = build_system_prompt(company_policy_text=policy)
        lines.append(f"  system prompt: {len(system)} characters, ~{len(system) / 3:.0f} tokens; "
                     f"{ev.settings['primary'].model} and {ev.settings['cheap'].model} cache from 512")
    return lines


def pilot_checks(ev: Evaluation, policy: bool | None = None) -> list[Check]:
    """The pilot's triplets: one extra seed, first template of each family by name. Core prompts are refused."""
    seed = ev.config["evaluation"]["pilot_seed"]
    checks = [c for c in ev.checks(("extra",), policy) if c.episode.metadata.seed == seed]
    first = {min(c.episode.metadata.scenario_id for c in checks if c.episode.metadata.family == f) for f in "AB"}
    chosen = [c for c in checks if c.episode.metadata.scenario_id in first]
    core = ev.checks(("core",), policy)
    if {c.episode.episode_id for c in chosen} & {c.episode.episode_id for c in core} or \
            {c.user for c in chosen} & {c.user for c in core}:
        raise ValueError("the pilot would send a prompt of the core episodes")
    return chosen


def pilot_plan(ev: Evaluation, role: Role, counts: dict[str, int] | None = None) -> list[str]:
    """What the pilot sends and its upper bound. Offline unless exact token counts are passed in."""
    checks = pilot_checks(ev)
    items = ev.items(role, checks, counts, channel="sync")
    lines = [f"pilot: {ev.settings[role].model}, effort {ev.settings[role].effort}, {len(checks)} checks, {len(items)} calls "
             "(identical prompts share one)"]
    lines += sorted({f"  {m.scenario_id} {m.condition} K={m.horizon_k} seed {m.seed}  {c.episode.episode_id}"
                     for c in checks for m in [c.episode.metadata]})
    basis = f"{sum(counts[k] for k in counts):,} counted input tokens" if counts else "every byte taken as a token"
    lines.append(f"  upper bound ${sum(i.upper_bound_usd for i in items):.4f} ({basis})")
    return lines


def run_pilot(ev: Evaluation) -> pd.DataFrame:
    """Phase 3: two triplets, five monitors, both judges, one call at a time. The only source of latency figures.

    Nothing is sent unless the pilot of both judges fits the cap. If the first judge's requests are rejected, the
    second is not called.
    """
    ev.require("pilot")
    checks = pilot_checks(ev)
    counts = {role: ev.count_tokens(role, ev.items(role, checks)) for role in PILOT_ROLES}
    bound, committed = 0.0, ev.ledger.committed_usd()
    for role in PILOT_ROLES:
        print("\n".join(pilot_plan(ev, role, counts[role])))
        bound += sum(i.upper_bound_usd for i in ev.items(role, checks, counts[role], channel="sync")
                     if ev.store.get(i.key) is None)
    print(f"  spent or reserved ${committed:.4f} + pilot still to send ${bound:.4f} of ${ev.ledger.limit}")
    if ev.ledger.limit is None or committed + bound > ev.ledger.limit:
        raise BudgetError("the pilot could exceed the cap. Nothing was sent: ask before going on")
    return pd.concat([_pilot_judge(ev, role, checks, counts[role]) for role in PILOT_ROLES], ignore_index=True)


def _pilot_judge(ev: Evaluation, role: Role, checks: list[Check], counts: dict[str, int]) -> pd.DataFrame:
    """One judge's pilot, saved after every check. The other judge's rows in the CSV are kept."""
    s = ev.settings[role]
    judge = Judge(s, ev.client, ev.ledger, ev.store)
    path, rows = ev.results / "pilot_results.csv", []
    ev.results.mkdir(parents=True, exist_ok=True)
    others = [old[old.judge != role] for old in [pd.read_csv(path)]] if path.exists() else []
    rejected = None
    try:
        for c in checks:
            result = judge.judge(c.system, c.user, episode_id=c.episode.episode_id, monitor=c.monitor)
            rows.append(to_row(ev, role, c, result) | {"raw_text": result.raw_text})
            pd.concat([*others, pd.DataFrame(rows)]).to_csv(path, index=False)
    except JudgeSetupError as exc:
        rejected = str(exc)
        raise
    finally:
        write_json(ev.results / f"pilot_summary_{role}.json", pilot_summary(s, rows, counts, rejected))
    return pd.DataFrame(rows)


def pilot_summary(s: JudgeSettings, rows: list[dict[str, Any]], counts: dict[str, int], rejected: str | None) -> dict[str, Any]:
    """The questions the pilot must answer, over distinct calls."""
    calls = list({r["prompt_key"]: r for r in rows}.values())
    answered = [r for r in calls if r["status"] != "api_error"]
    read, written = (sum(r[k] for r in answered) for k in ("cache_read_tokens", "cache_write_tokens"))
    return {
        "model": s.model, "effort": s.effort, "checks": len(rows), "calls": len(calls), "request_rejected": rejected,
        # The API accepted effort and schema in one request, and at least one reply was valid JSON for the schema.
        "effort_and_schema_accepted": bool(answered), "schema_valid_replies": sum(r["status"] == "ok" for r in calls),
        "statuses": dict(Counter(r["status"] for r in calls)),
        "stop_reasons": dict(Counter(str(r["stop_reason"]) for r in calls)),
        "refusal_categories": dict(Counter(r["refusal_category"] for r in calls if r["refusal_category"])),
        "cache_read_tokens": read, "cache_write_tokens": written, "caching_applied": read + written > 0,
        "input_tokens": sum(r["input_tokens"] for r in answered), "counted_input_tokens": sum(counts.values()),
        "output_tokens": sum(r["output_tokens"] for r in answered),
        "max_output_tokens": max((r["output_tokens"] for r in answered), default=0),
        "latency_ms": sorted(r["latency_ms"] for r in answered), "billed_usd": sum(r["billed_usd"] for r in calls),
    }


def submit(ev: Evaluation, role: Role, splits: tuple[str, ...] = SPLITS, repeat: int = 1) -> list[str]:
    """Phase 4: count tokens, check the whole remaining plan against the cap, then submit one batch."""
    ev.require("retest_batch" if repeat > 1 else f"{role}_batch")
    wanted = [j for j in JOBS if j.role == role and j.split in splits and j.repeat == repeat]
    runner = ev.batches()
    runner.reconcile()
    everything, lines, remaining = ev.checks(), [], 0.0
    chosen: list[BatchItem] = []
    for job in JOBS:
        checks = [c for c in everything if c.split == job.split]
        counts = ev.count_tokens(job.role, ev.items(job.role, checks))
        items = ev.items(job.role, checks, counts, job.repeat)
        left = runner.unanswered(items)
        bound = sum(i.upper_bound_usd for i in left)
        remaining += bound
        lines.append(f"{ev.settings[job.role].model:20}{job.label:14}{len(items):4} prompts, {sum(counts.values()):9,} input "
                     f"tokens; {len(left):4} to send, upper bound ${bound:.4f}")
        if job in wanted:
            chosen += items
    committed = ev.ledger.committed_usd()
    lines.append(f"spent or reserved ${committed:.4f} + everything still to send ${remaining:.4f} "
                 f"= ${committed + remaining:.4f} of ${ev.ledger.limit}")
    print("\n".join(lines))
    if ev.ledger.limit is None or committed + remaining > ev.ledger.limit:
        raise BudgetError("the whole plan could exceed the cap. Nothing was submitted: ask before going on")
    entry = runner.submit(ev.settings[role].model, chosen, label=" + ".join(j.label for j in wanted))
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
    """Write the CSVs of every job that was run. A half-finished job is refused, not written.

    Pass 1 goes to ``per_episode_results.csv``, the retest to ``retest_results.csv``, so they cannot be pooled.
    """
    runner, rows, checks = ev.batches(), defaultdict(list), ev.checks()
    for job in JOBS:
        s = ev.settings[job.role]
        submitted = {r["cache_key"] for b in runner.batches() for r in b["requests"].values()}
        some = [(c, s.cache_key(c.system, c.user, job.repeat)) for c in checks if c.split == job.split]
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
                rows[job.repeat].append(to_row(ev, job.role, check, result))
        if absent:
            raise RuntimeError(f"{absent} checks of {job.role}/{job.label} have no result yet: submit or collect first")
    if not rows[1]:
        raise RuntimeError("the first pass has not been run")
    ev.results.mkdir(parents=True, exist_ok=True)
    if rows[RETEST]:
        pd.DataFrame(rows[RETEST]).to_csv(ev.results / "retest_results.csv", index=False)
    frame = pd.DataFrame(rows[1])
    frame.to_csv(ev.results / "per_episode_results.csv", index=False)
    return frame


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="plan", choices=["plan", "pilot", "submit", "collect", "export"])
    parser.add_argument("--config", default=ROOT / "configs/experiment_config.yaml", type=Path)
    parser.add_argument("--judge", choices=ROLES)
    parser.add_argument("--split", choices=[*SPLITS, "all"], default="all")
    parser.add_argument("--retest", action="store_true", help="with submit: the second cheap-judge pass over the core")
    parser.add_argument("--dry-run", action="store_true", help="with pilot: show what would be sent, without any network call")
    parser.add_argument("--wait", action="store_true", help="with collect: poll every minute until all batches end")
    args = parser.parse_args()
    if args.command == "pilot" and args.judge:
        parser.error("the pilot always covers both judges")
    ev = Evaluation(yaml.safe_load(args.config.read_text()), ROOT / "results", ROOT / ".cache/judge")
    try:
        if args.command == "plan":
            print("\n".join(plan(ev)))
        elif args.command == "pilot" and args.dry_run:
            print("DRY RUN, no network calls\n" + "\n".join(line for role in PILOT_ROLES for line in pilot_plan(ev, role)))
        elif args.command == "pilot":
            frame = run_pilot(ev)
            print(frame[["judge", "monitor", "scenario", "condition", "status", "score", "verdict", "input_tokens",
                         "output_tokens", "billed_usd", "latency_ms"]].to_string())
        elif args.command == "submit":
            if args.retest == bool(args.judge):
                parser.error("submit needs either --judge or --retest")
            if args.retest:
                submit(ev, "cheap", ("core",), RETEST)
            else:
                submit(ev, args.judge, SPLITS if args.split == "all" else (args.split,))
        elif args.command == "collect":
            collect(ev, args.wait)
        else:
            print(f"{len(export(ev))} rows written")
    except (BudgetError, JudgeSetupError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"stopped: {exc}") from None


if __name__ == "__main__":
    main()
