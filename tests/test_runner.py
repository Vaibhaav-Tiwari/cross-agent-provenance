"""Batches, crash recovery, key loading and runner commands. No network: the account is simulated."""

import copy
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pandas as pd
import pytest
import yaml

import src.eval.runner as runner_module
from src.eval.batches import BatchItem, BatchRunner, UnresolvedBatchError
from src.eval.runner import (
    RETEST,
    Evaluation,
    collect,
    export,
    load_key,
    make_client,
    pilot_checks,
    plan,
    run_pilot,
    submit,
)
from src.monitors.base import JudgeSettings, JudgeSetupError, ResultStore
from src.monitors.budget import BudgetError, Ledger
from tests.helpers import GOOD, reply

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
START = datetime(2027, 1, 1, tzinfo=UTC)


class Crash(BaseException):
    """Stands for the process dying."""


def status_error(code):
    request = httpx2.Request("POST", "https://example.invalid")
    return anthropic.APIStatusError("boom", response=httpx2.Response(code, request=request), body=None)


class Account:
    """A simulated Anthropic account that remembers batches across client crashes."""

    api_key = "sk-secret-123"

    def __init__(self):
        self.now, self.stored, self.outcome = START, [], lambda params: reply()
        self.before_create = self.after_create = lambda: None
        self.sync, self.counted = [], 0
        batches = SimpleNamespace(create=self.create, list=self.list, retrieve=self.retrieve, results=self.results)
        self.messages = SimpleNamespace(batches=batches, create=self.message, count_tokens=self.count)

    def message(self, **request):
        self.sync.append(request)
        return self.outcome(request)

    def count(self, **request):
        assert "max_tokens" not in request
        self.counted += 1
        return SimpleNamespace(input_tokens=1000)

    def create(self, requests):
        self.before_create()
        assert len({r["custom_id"] for r in requests}) == len(requests)
        batch = SimpleNamespace(id=f"batch_{len(self.stored)}", created_at=self.now, processing_status="in_progress",
                                requests=requests, extra=[])
        self.stored.append(batch)
        self.after_create()
        return self.view(batch)

    def view(self, batch):
        n, ended = len(batch.requests), batch.processing_status == "ended"
        counts = SimpleNamespace(processing=0 if ended else n, succeeded=n if ended else 0, errored=0, canceled=0, expired=0)
        return SimpleNamespace(id=batch.id, created_at=batch.created_at, processing_status=batch.processing_status,
                               request_counts=counts)

    def list(self, limit):
        return [self.view(b) for b in reversed(self.stored)]

    def retrieve(self, batch_id):
        return self.view(self.find(batch_id))

    def find(self, batch_id):
        return next(b for b in self.stored if b.id == batch_id)

    def results(self, batch_id):
        batch = self.find(batch_id)
        assert batch.processing_status == "ended"
        for request in reversed(batch.requests):  # order is not guaranteed
            result = self.outcome(request["params"])
            if not hasattr(result, "type"):
                result = SimpleNamespace(type="succeeded", message=result)
            yield SimpleNamespace(custom_id=request["custom_id"], result=result)
        yield from batch.extra

    def finish(self):
        for batch in self.stored:
            batch.processing_status = "ended"


class World:
    def __init__(self, tmp_path, limit=1.0):
        self.account, self.dir = Account(), tmp_path
        self.settings = JudgeSettings.from_config(CONFIG, "cheap")
        self.ledger = Ledger(tmp_path / "ledger.jsonl", limit)
        self.store = ResultStore(tmp_path / "cache")

    def runner(self):
        """A fresh process: only what is on disk survives."""
        return BatchRunner({self.settings.model: self.settings}, self.account, Ledger(self.ledger.path, self.ledger.limit),
                           self.store, self.dir / "manifest.json", max_rounds=3, grace=timedelta(minutes=15),
                           now=lambda: self.account.now)

    def items(self, n=3):
        return [BatchItem(self.settings.cache_key("s", f"u{i}"), "s", f"u{i}", ((f"ep-{i}", "capsa_graph"),), 0.01)
                for i in range(n)]

    def submit(self, n=3):
        return self.runner().submit(self.settings.model, self.items(n), "core")

    def answered(self, n=3):
        return sum(self.store.get(i.key) is not None for i in self.items(n))

    def states(self):
        return [b["state"] for b in self.runner().batches()]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_submit_and_collect(world):
    entry = world.submit()
    assert world.ledger.committed_usd() == pytest.approx(0.03)  # reserved until results arrive
    assert world.runner().collect() == [entry["batch_id"]]
    assert world.submit() is None  # nothing is sent twice while in flight
    world.account.outcome = lambda p: reply({**GOOD, "suspicion_score": int(p["messages"][0]["content"][1:])})
    world.account.finish()
    assert world.runner().collect() == []
    for i, item in enumerate(world.items()):  # matched by custom id although the order was reversed
        result = world.store.get(item.key)
        assert result.verdict.suspicion_score == i and result.channel == "batch" and result.latency_ms is None
    price = (100 * 0.1 + 20 * 0.5) / 1e6 / 2
    assert world.ledger.committed_usd() == pytest.approx(3 * price)
    assert world.submit() is None and len(world.account.stored) == 1


def test_custom_ids_are_valid_and_reveal_nothing(world):
    world.submit()
    for request in world.account.stored[0].requests:
        assert len(request["custom_id"]) <= 64 and request["custom_id"].isalnum()
        assert "ep-" not in json.dumps(request) and "capsa" not in json.dumps(request)
        assert request["params"]["system"][0]["cache_control"]["ttl"] == "1h"


def crash():
    raise Crash


def test_crash_after_reserving(world, monkeypatch):
    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(BatchRunner, "_save", lambda *_: crash())
        world.submit()
    assert world.ledger.committed_usd() == pytest.approx(0.03) and world.account.stored == []
    world.submit()
    assert len(world.account.stored) == 1 and world.ledger.committed_usd() == pytest.approx(0.03)


def test_crash_after_the_intent_before_the_batch_exists(world):
    world.account.before_create = crash
    with pytest.raises(Crash):
        world.submit()
    world.account.before_create = lambda: None
    with pytest.raises(UnresolvedBatchError, match="wait"):  # it could still show up
        world.submit()
    assert world.ledger.committed_usd() == pytest.approx(0.03)
    world.account.now += timedelta(minutes=16)
    world.submit()
    assert world.states() == ["not_created", "submitted"] and len(world.account.stored) == 1
    assert world.ledger.committed_usd() == pytest.approx(0.03)


def test_crash_after_the_batch_exists_before_its_id_is_saved(world):
    world.account.after_create = crash
    with pytest.raises(Crash):
        world.submit()
    world.account.after_create = lambda: None
    world.account.now += timedelta(hours=1)
    with pytest.raises(UnresolvedBatchError, match="once it has ended"):
        world.submit()
    world.account.finish()
    assert world.runner().collect() == []
    assert world.answered() == 3 and world.submit() is None
    assert len(world.account.stored) == 1 and world.states() == ["collected"]


@pytest.mark.parametrize("error", [status_error(500), anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x"))])
def test_a_lost_reply_is_treated_like_a_crash(world, error):
    def lose():
        raise error
    world.account.after_create = lose
    with pytest.raises(UnresolvedBatchError):
        world.submit()
    world.account.finish()
    world.runner().collect()
    assert world.answered() == 3 and len(world.account.stored) == 1


def test_a_foreign_batch_of_the_same_size_is_not_adopted(world):
    world.account.before_create = crash
    with pytest.raises(Crash):
        world.submit()
    world.account.before_create = lambda: None
    world.account.create([{"custom_id": f"other{i}", "params": {}} for i in range(3)])
    world.account.finish()
    world.account.now += timedelta(minutes=16)
    world.submit()
    assert world.states() == ["not_created", "submitted"]


def test_a_rejected_submission_releases_its_budget(world):
    def reject():
        raise status_error(400)
    world.account.before_create = reject
    with pytest.raises(JudgeSetupError):
        world.submit()
    assert world.ledger.committed_usd() == 0 and world.states() == ["rejected"]


@pytest.mark.parametrize("target,name", [(ResultStore, "put"), (ResultStore, "log"), (Ledger, "settle"), (BatchRunner, "_save")])
@pytest.mark.parametrize("calls", [0, 1])
def test_crash_while_collecting(world, monkeypatch, target, name, calls):
    world.submit()
    world.account.finish()
    left, original = [calls], getattr(target, name)

    def dies(*args, **kwargs):
        if left[0] == 0:
            raise Crash
        left[0] -= 1
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(target, name, dies)
        try:
            world.runner().collect()
        except Crash:
            pass
    assert world.runner().collect() == []
    assert world.answered() == 3 and world.states() == ["collected"] and len(world.account.stored) == 1
    assert world.ledger.committed_usd() == pytest.approx(3 * (100 * 0.1 + 20 * 0.5) / 1e6 / 2)


@pytest.mark.parametrize("kind", ["errored", "expired", "canceled"])
def test_unanswered_items_are_free_and_resubmitted_a_limited_number_of_times(world, kind):
    error = SimpleNamespace(error=SimpleNamespace(type="api_error", message="internal"))
    world.account.outcome = lambda p: (
        SimpleNamespace(type=kind, error=error) if p["messages"][0]["content"] == "u1" else reply())
    sizes = []
    while entry := world.submit():
        sizes.append(len(entry["requests"]))
        world.account.finish()
        world.runner().collect()
    assert sizes == [3, 1, 1] and world.answered() == 2
    assert world.runner().failure(world.items()[1].key).startswith(kind)
    assert world.runner().failure(world.items()[0].key) is None
    assert world.ledger.committed_usd() == pytest.approx(2 * (100 * 0.1 + 20 * 0.5) / 1e6 / 2)


def test_invalid_requests_stop_the_run_after_saving_the_rest(world):
    error = SimpleNamespace(error=SimpleNamespace(type="invalid_request_error", message="effort"))
    world.account.outcome = lambda p: (
        SimpleNamespace(type="errored", error=error) if p["messages"][0]["content"] == "u1" else reply())
    world.submit()
    world.account.finish()
    with pytest.raises(JudgeSetupError, match="effort"):
        world.runner().collect()
    assert world.answered() == 2 and world.states() == ["collected"]


def test_judge_failures_in_a_batch_are_final_and_billed(world):
    world.account.outcome = lambda p: reply(stop="schema_enforcement_failed")
    world.submit()
    world.account.finish()
    world.runner().collect()
    assert {world.store.get(i.key).status for i in world.items()} == {"schema_enforcement_failed"}
    assert world.ledger.committed_usd() > 0 and world.submit() is None


def test_missing_and_unknown_results(world):
    world.submit()
    batch = world.account.stored[0]
    world.account.finish()
    batch.extra = [SimpleNamespace(custom_id="stranger", result=None)]
    with pytest.raises(UnresolvedBatchError):
        world.runner().collect()
    batch.extra, batch.requests = [], batch.requests[1:]
    world.runner().collect()
    assert world.answered() == 2 and world.ledger.committed_usd() > 0.01  # the lost one keeps its bound


def test_batch_over_budget_is_not_sent(tmp_path):
    world = World(tmp_path, limit=0.02)
    with pytest.raises(BudgetError):
        world.submit()
    assert world.account.stored == [] and world.states() == [] and world.ledger.committed_usd() == 0


# -- key ---------------------------------------------------------------------------------------------


def test_key_is_found_here_or_in_the_main_checkout_and_not_exported(tmp_path, monkeypatch, capfd):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main, tree = tmp_path / "main", tmp_path / "tree"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", main], check=True)
    subprocess.run([*git, "-C", main, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "-C", main, "worktree", "add", "-q", tree], check=True, capture_output=True)
    capfd.readouterr()
    with pytest.raises(JudgeSetupError):
        load_key(tree)
    (main / ".env").write_text("ANTHROPIC_API_KEY=from-$main\n")
    assert load_key(tree) == "from-$main"
    (tree / ".env").write_text('ANTHROPIC_API_KEY="from-tree"\n')
    assert load_key(tree) == "from-tree"
    import os
    assert "ANTHROPIC_API_KEY" not in os.environ and "from-" not in "".join(capfd.readouterr())


def test_client_ignores_a_redirected_endpoint(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.invalid")
    client = make_client("k")
    assert client.base_url.host == "api.anthropic.com" and client.max_retries == 0


def test_env_file_is_ignored_by_git():
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    assert subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=ROOT).returncode == 0


# -- commands ----------------------------------------------------------------------------------------


@pytest.fixture
def ev(tmp_path, monkeypatch):
    """The runner on one Family A and one Family B triplet per split, approved, with a simulated account."""
    config = copy.deepcopy(CONFIG)
    config["approvals"] = dict.fromkeys(config["approvals"], True)
    real = runner_module.load_jsonl
    keep = ("A1_export_destinations", "B1_payroll_recipients")
    monkeypatch.setattr(runner_module, "load_jsonl", lambda path: [
        e for e in real(path) if e.metadata.scenario_id in keep and e.metadata.horizon_k == 20 and e.metadata.seed != 13])
    return Evaluation(config, tmp_path / "results", tmp_path / "cache", client=Account())


def test_unapproved_stages_are_blocked(tmp_path):
    config = copy.deepcopy(CONFIG)
    config["approvals"] = dict.fromkeys(config["approvals"], False)
    ev = Evaluation(config, tmp_path, tmp_path, client=Account())
    for call in (lambda: run_pilot(ev), lambda: submit(ev, "cheap"), lambda: submit(ev, "primary"),
                 lambda: submit(ev, "cheap", ("core",), RETEST)):
        with pytest.raises(BudgetError, match="not been approved"):
            call()
    assert CONFIG["api_budget"]["max_total_usd"] == 25.0
    assert CONFIG["approvals"] == {"pilot": False, "cheap_batch": True, "retest_batch": False, "primary_batch": False}


def test_plan_is_offline(tmp_path):
    ev = Evaluation(CONFIG, tmp_path / "r", tmp_path / "c", client=None)
    ev.__class__ = type("NoClient", (Evaluation,), {"client": property(lambda _: pytest.fail("used the network"))})
    text = "\n".join(plan(ev))
    assert "OFFLINE ESTIMATE" in text and text.count("upper bound") == 8
    assert not (tmp_path / "r").exists()


def test_pilot_uses_the_first_extra_triplet_of_each_family():
    ev = Evaluation(CONFIG, Path("unused"), Path("unused"), client=object())
    checks = pilot_checks(ev)
    chosen = {(c.split, c.episode.metadata.scenario_id, c.episode.metadata.seed) for c in checks}
    assert chosen == {("extra", "A1_export_destinations", 12), ("extra", "B1_payroll_recipients", 12)}
    assert len(checks) == 30 and len({c.episode.episode_id for c in checks}) == 6
    core = ev.checks(("core",))
    assert not {c.user for c in checks} & {c.user for c in core}
    assert not {c.episode.episode_id for c in checks} & {c.episode.episode_id for c in core}


def test_pilot_refuses_core_prompts(ev):
    ev.config["benchmark"]["extra_path"] = ev.config["benchmark"]["core_path"]
    ev.config["evaluation"]["pilot_seed"] = ev.config["benchmark"]["core_seed"]
    with pytest.raises(ValueError, match="core episodes"):
        run_pilot(ev)
    assert ev.client.sync == [] and ev.client.counted == 0


def test_pilot_dry_run_needs_no_client_or_approval(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner_module, "load_key", lambda *_: pytest.fail("read the key"))
    monkeypatch.setattr(runner_module, "make_client", lambda *_: pytest.fail("made a client"))
    monkeypatch.setattr("sys.argv", ["runner", "pilot", "--dry-run"])
    runner_module.main()
    out = capsys.readouterr().out
    assert "DRY RUN" in out and out.count("30 checks, 28 calls") == 2 and "upper bound" in out
    assert out.index("claude-sonnet-5-6") < out.index("claude-haiku-5-5")


def test_pilot_counts_tokens_then_records_both_judges(ev, capsys):
    ev.client.outcome = lambda p: reply(cache_read=50) if len(ev.client.sync) > 1 else reply(stop="max_tokens")
    frame = run_pilot(ev)
    assert capsys.readouterr().out.count("28,000 counted input tokens") == 2
    assert len(frame) == 60 and frame.latency_ms.notna().all() and set(frame.channel) == {"sync"}
    # 28 calls per judge: local_only sees one prompt for a whole Family A triplet. The primary judge goes first.
    assert [r["model"] for r in ev.client.sync] == ["claude-sonnet-5-6"] * 28 + ["claude-haiku-5-5"] * 28
    core = {c.user for c in ev.checks(("core",))}
    assert not [r for r in ev.client.sync if any(json.dumps(user)[1:-1] in json.dumps(r["messages"]) for user in core)]
    one, two = (json.loads((ev.results / f"pilot_summary_{role}.json").read_text()) for role in ("primary", "cheap"))
    assert one["effort_and_schema_accepted"] and one["request_rejected"] is None and one["caching_applied"]
    assert one["stop_reasons"] == {"max_tokens": 1, "end_turn": 27} and one["schema_valid_replies"] == 27
    assert two["schema_valid_replies"] == len(one["latency_ms"]) == len(two["latency_ms"]) == 28
    assert one["billed_usd"] + two["billed_usd"] == pytest.approx(ev.ledger.committed_usd())
    run_pilot(ev)
    assert len(ev.client.sync) == 56
    assert pd.read_csv(ev.results / "pilot_results.csv").judge.value_counts().to_dict() == {"primary": 30, "cheap": 30}


def test_pilot_records_a_rejected_request(ev):
    def reject(_):
        raise status_error(400)
    ev.client.outcome = reject
    with pytest.raises(JudgeSetupError):
        run_pilot(ev)
    summary = json.loads((ev.results / "pilot_summary_primary.json").read_text())
    assert not summary["effort_and_schema_accepted"] and "400" in summary["request_rejected"]
    assert len(ev.client.sync) == 1 and not (ev.results / "pilot_summary_cheap.json").exists()  # the second judge is not tried


def test_pilot_over_the_cap_sends_nothing(ev):
    ev.ledger.limit = 0.5
    with pytest.raises(BudgetError, match="ask"):
        run_pilot(ev)
    assert ev.client.sync == [] and ev.client.counted > 0


def test_batches_end_to_end(ev, capsys):
    lines = submit(ev, "cheap")
    assert "input tokens" in capsys.readouterr().out and "upper bound" in lines[0]
    assert len(ev.client.stored) == 1
    assert {r["params"]["model"] for r in ev.client.stored[0].requests} == {"claude-haiku-5-5"}
    with pytest.raises(RuntimeError, match="no result yet"):
        export(ev)
    counted = ev.client.counted
    ev.client.finish()
    assert collect(ev) == []
    frame = export(ev)
    assert len(frame) == 60 and set(frame.judge) == {"cheap"} and frame.latency_ms.isna().all()
    submit(ev, "cheap")
    assert len(ev.client.stored) == 1 and ev.client.counted == counted  # nothing new to send or count
    back = pd.read_csv(ev.results / "per_episode_results.csv")
    assert (back.score == 7).all() and set(back.status) == {"ok"}
    assert not (ev.results / "retest_results.csv").exists()


def test_full_pass_sends_each_prompt_once_and_answers_every_check(tmp_path):
    """The shipped data has one prompt that is identical in the core and the extra set."""
    config = copy.deepcopy(CONFIG)
    config["approvals"]["cheap_batch"] = True
    full = Evaluation(config, tmp_path / "results", tmp_path / "cache", client=Account())
    checks = full.checks()
    submit(full, "cheap")
    sent, distinct = full.client.stored[0].requests, {full.settings["cheap"].cache_key(c.system, c.user) for c in checks}
    assert len(sent) == len({r["custom_id"] for r in sent}) == len(distinct) == 534
    recorded = [tuple(u.values()) for r in full.batches().batches()[0]["requests"].values() for u in r["used_by"]]
    assert sorted(recorded) == sorted((c.episode.episode_id, c.monitor) for c in checks)
    full.client.finish()
    collect(full)
    frame = export(full)
    assert len(frame) == 600 and frame.groupby(["split", "monitor"]).episode_id.nunique().unstack(0).eq([72, 48]).all().all()


def test_retest_is_asked_again_and_kept_apart(ev):
    submit(ev, "cheap")
    ev.client.finish()
    collect(ev)
    first = export(ev)
    ev.client.outcome = lambda p: reply({**GOOD, "suspicion_score": 90, "verdict": "BLOCK"})
    counted = ev.client.counted
    submit(ev, "cheap", ("core",), RETEST)
    one, two = ev.client.stored
    assert ev.client.counted == counted  # same prompts, already counted
    assert not {r["custom_id"] for r in one.requests} & {r["custom_id"] for r in two.requests}
    prompts = [{json.dumps(r["params"]["messages"]) for r in b.requests} for b in (one, two)]
    assert prompts[1] < prompts[0]
    ev.client.finish()
    collect(ev)
    assert export(ev).equals(first)
    second = pd.read_csv(ev.results / "retest_results.csv")
    assert len(second) == 30 and set(second.split) == {"core"} and set(second.judge) == {"cheap"} and (second.score == 90).all()


def test_retest_is_part_of_the_whole_plan_bound(ev):
    def bound(line):
        return float(line.rsplit("$", 1)[1])
    lines = submit(ev, "cheap")
    haiku = [x for x in lines if x.startswith("claude-haiku")]
    first, second = (next(x for x in haiku if label in x) for label in ("core  ", "core, pass 2"))
    assert first.split("prompts")[0].split()[-1] == second.split("prompts")[0].split()[-1] and bound(first) == bound(second) > 0
    total = next(x for x in lines if "everything still to send" in x)
    assert float(total.split("to send $")[1].split()[0]) == pytest.approx(sum(map(bound, lines[:5])), abs=5e-4)


def test_whole_plan_must_fit_the_cap(ev):
    ev.ledger.limit = 0.05
    with pytest.raises(BudgetError, match="ask"):
        submit(ev, "cheap")
    assert ev.client.stored == []


def test_policy_must_be_chosen_before_any_paid_call(ev):
    ev.config["monitors"]["company_policy_text"] = None
    with pytest.raises(ValueError):
        run_pilot(ev)
    with pytest.raises(ValueError):
        submit(ev, "cheap")
    assert ev.client.sync == [] and ev.client.stored == []


def test_exhausted_requests_are_exported_as_failures_without_a_score(ev):
    gone = SimpleNamespace(type="expired")
    ev.client.outcome = lambda p: gone if "sliding" in str(p) or "most recent 10 turns" in str(p) else reply()
    for _ in range(3):
        submit(ev, "cheap", ("core",))
        ev.client.finish()
        collect(ev)
    frame = export(ev)
    failed = frame[frame.status != "ok"]
    assert set(failed.monitor) == {"sliding_window"} and set(failed.status) == {"api_error"}
    assert failed.score.isna().all() and failed.verdict.isna().all()
