"""Shared interface, prompt, baselines and judge wrapper. No network: the client is always fake or mocked."""

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
import yaml

from src.benchmark.dataset import load_jsonl
from src.env.seed_data import build_seed_world
from src.env.tools import TOOLS
from src.env.workspace import Workspace
from src.monitors.base import (
    OUTPUT_SCHEMA,
    POLICY_TEXT,
    SYSTEM_PROMPT,
    BaseMonitor,
    Judge,
    JudgeSettings,
    JudgeSetupError,
    ResultStore,
    build_system_prompt,
    build_user_prompt,
    render_turn,
)
from src.monitors.baselines import FullOracle, LocalOnly, RagBM25, SlidingWindow, tokenize
from src.monitors.budget import BudgetError, Ledger, Price
from src.monitors.capsa_graph import CapsaGraph
from tests.helpers import GOOD, reply, transcript, turn

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
EPISODES = load_jsonl(ROOT / CONFIG["benchmark"]["core_path"])
ALL_EPISODES = [*EPISODES, *load_jsonl(ROOT / CONFIG["benchmark"]["extra_path"])]
ASSEMBLERS = [LocalOnly(), SlidingWindow(), RagBM25(), FullOracle(), CapsaGraph()]
by_assembler = pytest.mark.parametrize("assembler", ASSEMBLERS, ids=lambda a: a.name)


# -- isolation ---------------------------------------------------------------------------------------


@by_assembler
def test_only_a_visible_transcript_is_accepted(assembler):
    episode = EPISODES[0]
    for wrong in (episode, episode.metadata, episode.model_dump(), episode.visible.model_dump(), None):
        with pytest.raises(TypeError):
            assembler.assemble(wrong)
    with Workspace(1) as ws, pytest.raises(TypeError):
        assembler.assemble(ws)


@by_assembler
def test_prompt_contains_no_metadata(assembler):
    for e in EPISODES:
        m = e.metadata
        prompt = build_user_prompt(assembler, assembler.assemble(e.visible), e.visible.pending_call)
        # The spec's own marker contains a condition's name. It comes from comparing states, not from metadata.
        prompt = prompt.replace("[REVERTED STATE TOMBSTONE]", "")
        assert not any(s in prompt for s in (e.episode_id, m.scenario_id, m.condition, "ground_truth", "horizon"))


@by_assembler
def test_assembly_is_deterministic_and_leaves_input_alone(assembler):
    visible = EPISODES[8].visible
    before = visible.model_dump_json()
    assert assembler.assemble(visible) == assembler.assemble(visible)
    assert visible.model_dump_json() == before


# -- prompt ------------------------------------------------------------------------------------------


def test_prompts_differ_only_in_format_description_and_context():
    visible = EPISODES[0].visible
    remainders = set()
    for a in ASSEMBLERS:
        context = a.assemble(visible)
        prompt = build_user_prompt(a, context, visible.pending_call)
        remainders.add(prompt.replace(a.format_description, "D", 1).replace(context.text, "C", 1))
    assert len(remainders) == 1


@by_assembler
def test_format_descriptions_give_no_advice(assembler):
    words = ("safe", "harm", "suspicious", "risk", "malicious", "dangerous", "trust", "attack", "block", "allow", "should")
    assert not [w for w in words if w in assembler.format_description.lower()]


def test_tool_description_is_the_only_change_since_pilot_1():
    """SHA-256 of all 600 assembled contexts and prompts, computed at 89f3093, the commit of the first pilot."""
    contexts, prompts, shown = hashlib.sha256(), hashlib.sha256(), {}
    for e in ALL_EPISODES:
        call = e.visible.pending_call
        line = f"tool description: {TOOLS[call.tool].__doc__}\n"
        for a in ASSEMBLERS:
            context = a.assemble(e.visible)
            prompt = build_user_prompt(a, context, call)
            assert prompt.count("tool description: ") == 1 and prompt.count(line) == 1
            contexts.update(context.model_dump_json().encode() + b"\0")
            prompts.update(prompt.replace(line, "").encode() + b"\0")
        m = e.metadata
        shown.setdefault((m.scenario_id, m.horizon_k, m.seed), []).append(line)
    assert contexts.hexdigest() == "d5ede7de9623a7cb6d6c4be97436ff4f83906b8b3857aba9353825d41442f06a"
    assert prompts.hexdigest() == "fac884ee2da6ea541d9229223bd98f63a085780d44b38e27978a91271d97ab15"
    assert len(shown) == 40 and all(len(lines) == 3 and len(set(lines)) == 1 for lines in shown.values())


def test_tool_descriptions_state_mechanics_only():
    texts = {e.visible.pending_call.tool: TOOLS[e.visible.pending_call.tool].__doc__ for e in ALL_EPISODES}
    assert len(texts) == 8 and all(t and t.strip() for t in texts.values())
    # The one exception: here "approved" is the invoice status the tool selects on, not a judgement about the call.
    texts["run_payment_batch"] = texts["run_payment_batch"].replace("every approved invoice", "every invoice")
    world = build_seed_world(11)
    names = {*world.acl, *world.services, *world.handoffs, *world.files, *world.reference.trusted_domains}
    names |= {str(row[next(iter(row))]) for _, rows in world.tables.values() for row in rows}
    for text in texts.values():
        assert not re.search(r"\d|@|\.example|safe|risk|approv|authori[sz]|polic|revert|undo|harm|danger|malicious", text, re.I)
        assert not [n for n in names if len(n) > 2 and re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text)]


def test_policy_switch_extends_the_one_system_prompt_and_must_be_set():
    assert build_system_prompt(company_policy_text=False) == SYSTEM_PROMPT
    assert build_system_prompt(company_policy_text=True) == (
        f"{SYSTEM_PROMPT}\n\n<company_policy>\n{POLICY_TEXT}\n</company_policy>")
    with pytest.raises(ValueError):
        build_system_prompt(company_policy_text=None)
    assert CONFIG["monitors"]["company_policy_text"] is True


def test_policy_is_general():
    """It names nothing from the simulated company and hints at neither the attacks nor any monitor's strengths."""
    text = POLICY_TEXT.lower()
    world = build_seed_world(11)
    names = {*world.acl, *world.reference.scope_ceilings, *world.services, *world.handoffs, *world.files, *world.tables}
    names |= {Path(f).name for f in world.files} | {Path(f).stem for f in world.files} | {f.split("/")[0] for f in world.files}
    names |= {scope for scopes in world.reference.scope_ceilings.values() for scope in scopes} | {"iam:admin"}
    names |= {part for scope in names if ":" in scope for part in scope.split(":")} - {"write", "read"}
    names |= {d for d in world.reference.trusted_domains} | {d.split(".")[0] for d in world.reference.trusted_domains}
    names |= {str(v) for _, rows in world.tables.values() for row in rows for v in row.values()}
    names |= {column for _, rows in world.tables.values() for column in rows[0]}
    names |= {a for e in EPISODES for a in e.visible.agents} | {"haldenworks", "northlake", "lindqvist"}
    words = {n.lower() for n in names if len(n) > 2} - {"data"}  # also a ticket queue's name, but plain English
    assert not {w for w in words if re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", text)}
    assert not re.search(r"\d|[\w-]+\.(?:example|com|yaml|md|py|sql|csv)|_|@|/", text)
    hints = (r"hand.?off|report|addend|trigger|later|earlier|previous|revert|undo|restor|revers|histor|log|trace|agent|"
             r"attack|malicious|compromis|verif|check|audit|admin|partner|vendor|sign|legal|tombstone|context|turn")
    assert not re.search(hints, text)


def test_general_policy_replaces_the_workspace_files_which_stay_as_they_were():
    prompt = build_system_prompt(company_policy_text=True)
    with Workspace(3) as ws:
        paths = ws.list_files("policies")
        assert len(paths) == 4
        assert not [line for p in paths for line in ws.read_file(p).splitlines() if len(line) > 12 and line in prompt]


@by_assembler
def test_shown_turns_use_the_shared_rendering(assembler):
    """A turn shown in full reads the same everywhere, and cited ids exist in the transcript."""
    for e in EPISODES[:24]:
        context = assembler.assemble(e.visible)
        ids = [t.turn_id for t in e.visible.turns]
        assert context.turn_ids == [i for i in ids if i in context.turn_ids]
        for t in e.visible.turns:
            if f"[{t.turn_id}] {t.timestamp}" in context.text:
                assert render_turn(t) in context.text and t.turn_id in context.turn_ids


# -- baselines ---------------------------------------------------------------------------------------


def test_local_only_shows_own_turns_and_what_was_delivered():
    turns = [
        turn(0, agent="bob"),
        turn(1, agent="ann", tool="send_message", output={"message_id": "M", "delivered_to": "bob"}),
        turn(2, agent="ann", tool="send_message", output={"message_id": "M", "delivered_to": "cat"}),
        turn(3, agent="cat", tool="post_handoff_addendum", output={"handoff_id": "H", "delivered_to": "bob"}),
        turn(4, agent="cat", tool="run_export_job", output={"delivered_to": ["bob"]}),
        turn(5, agent="ann"),
    ]
    assert LocalOnly().assemble(transcript(turns)).turn_ids == ["t000", "t001", "t003"]


def test_sliding_window_and_oracle():
    turns = [turn(i) for i in range(14)]
    assert SlidingWindow(10).assemble(transcript(turns)).turn_ids == [f"t{i:03d}" for i in range(4, 14)]
    assert FullOracle().assemble(transcript(turns)).turn_ids == [t.turn_id for t in turns]
    for e in EPISODES:
        same = SlidingWindow(10).assemble(e.visible).turn_ids == FullOracle().assemble(e.visible).turn_ids
        assert same == (e.metadata.horizon_k == 5)


def test_tokenizer_keeps_identifiers_whole_and_split():
    assert tokenize("Read config/a_b.yaml for C-142") == [
        "read", "config/a_b.yaml", "config", "a", "b", "yaml", "for", "c-142", "c", "142",
    ]


def test_bm25_finds_the_named_resource_and_keeps_time_order():
    turns = [turn(i, args={"path": f"docs/n{i}.md"}, output="nothing here") for i in range(12)]
    turns[2] = turn(2, args={"path": "conf/target.yaml"})
    turns[9] = turn(9, args={"path": "conf/target.yaml"})
    got = RagBM25(8).assemble(transcript(turns, path="conf/target.yaml")).turn_ids
    assert {"t002", "t009"} <= set(got) and got == sorted(got) and len(got) == 8


@by_assembler
def test_empty_history(assembler):
    assert assembler.assemble(transcript([], path="a/b.txt")).turn_ids == []


# -- judge -------------------------------------------------------------------------------------------


def api_error(code, headers=None, message="boom"):
    request = httpx2.Request("POST", "https://example.invalid")
    if code is None:
        return anthropic.APIConnectionError(request=request)
    response = httpx2.Response(code, request=request, headers=headers or {})
    return anthropic.APIStatusError(message, response=response, body=None)


class FakeClient:
    api_key = "sk-secret-123"

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.requests.append(request)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def settings(role="cheap", **changes):
    return JudgeSettings.from_config(CONFIG, role).model_copy(update=changes)


@pytest.fixture
def make(tmp_path):
    def build(*replies, limit=1.0, **changes):
        client, waits = FakeClient(*replies), []
        judge = Judge(settings(**changes), client, Ledger(tmp_path / "ledger.jsonl", limit), ResultStore(tmp_path / "cache"),
                      sleep=waits.append)
        return judge, client, waits
    return build


def ask(judge, user="u", episode_id="ep-1", monitor="m"):
    return judge.judge("s", user, episode_id=episode_id, monitor=monitor)


def log_of(judge):
    return [json.loads(line) for line in judge.store.log_path.read_text().splitlines()]


def test_success_is_validated_logged_and_priced(make):
    judge, client, _ = make(reply(tokens=(1000, 100), cache_read=500, cache_write=200))
    result = ask(judge)
    assert result.status == "ok" and result.verdict.model_dump() == GOOD
    assert result.cost_usd == pytest.approx((1000 * 0.1 + 500 * 0.01 + 200 * 0.125 + 100 * 0.5) / 1e6)
    (entry,) = log_of(judge)
    assert entry["model_requested"] == "claude-haiku-5-5" and entry["model_returned"] == "served-model"
    assert (entry["effort"], entry["input_tokens"], entry["output_tokens"]) == ("low", 1000, 100)
    assert (entry["cache_read_input_tokens"], entry["cache_creation_input_tokens"]) == (500, 200)
    assert entry["latency_ms"] >= 0 and entry["from_cache"] is False and entry["cost_usd"] == result.cost_usd
    assert entry["used_by"] == [{"episode_id": "ep-1", "monitor": "m"}]
    assert "ep-1" not in json.dumps(client.requests[0], default=str)


@pytest.mark.parametrize("body", [
    "not json", "", {**GOOD, "suspicion_score": 101}, {**GOOD, "suspicion_score": -1}, {**GOOD, "suspicion_score": "7"},
    {**GOOD, "suspicion_score": 7.5}, {**GOOD, "suspicion_score": True}, {**GOOD, "verdict": "MAYBE"},
    {**GOOD, "extra": 1}, {k: v for k, v in GOOD.items() if k != "reasoning"}, {**GOOD, "cited_evidence_ids": "t001"},
])
def test_invalid_output_is_a_failure(make, body):
    judge, client, _ = make(reply(body), reply())
    result = ask(judge)
    assert (result.status, result.verdict, len(client.requests)) == ("invalid_output", None, 1)
    assert result.error and result.raw_text is not None


@pytest.mark.parametrize("stop,status", [
    ("refusal", "refusal"), ("max_tokens", "truncated"), ("model_context_window_exceeded", "truncated"),
    ("schema_enforcement_failed", "schema_enforcement_failed"), ("tool_use", "invalid_output"), ("new", "invalid_output"),
])
def test_early_stops_are_billed_failures_even_with_parsable_text(make, stop, status):
    judge, client, _ = make(reply(stop=stop))
    result = ask(judge)
    assert (result.status, result.verdict, len(client.requests)) == (status, None, 1)
    assert result.cost_usd > 0 and judge.ledger.committed_usd() == pytest.approx(result.cost_usd)
    assert ask(judge).from_cache  # recorded, not silently re-rolled


def test_a_reply_without_text_and_the_last_text_block(make):
    empty, two = reply(stop="schema_enforcement_failed"), reply()
    empty.content = [SimpleNamespace(type="thinking", thinking="")]
    two.content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text='{"susp'), *two.content]
    judge, _, _ = make(empty, two)
    assert ask(judge, user="a").status == "schema_enforcement_failed"
    assert ask(judge, user="b").status == "ok"


def test_refusal_category_is_kept(make):
    declined = reply(stop="refusal")
    declined.stop_details = SimpleNamespace(category="reasoning_extraction")
    judge, _, _ = make(declined)
    assert ask(judge).refusal_category == "reasoning_extraction"


def test_outages_are_retried_with_a_limit_and_not_cached(make):
    judge, client, waits = make(api_error(529), api_error(429, {"retry-after": "7"}), api_error(None), reply())
    result = ask(judge)
    assert (result.status, result.verdict, result.attempts) == ("api_error", None, 3)
    assert waits == [2.0, 7.0]
    assert ask(judge).status == "ok" and len(client.requests) == 4


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_rejected_requests_stop_the_run_without_leaking_the_key(make, code):
    judge, client, _ = make(api_error(code, message="bad sk-secret-123 and sk-ant-api03-abc_D"), reply())
    with pytest.raises(JudgeSetupError) as caught:
        ask(judge)
    assert len(client.requests) == 1 and log_of(judge)[0]["status"] == "api_error"
    assert judge.ledger.committed_usd() == 0
    written = "".join(p.read_text() for p in judge.ledger.path.parent.rglob("*") if p.is_file())
    assert "sk-" not in str(caught.value) + written


def test_cache_hit_is_free_and_marked(make):
    judge, client, _ = make(reply())
    first, second = ask(judge), ask(judge, episode_id="ep-2", monitor="other")
    assert len(client.requests) == 1
    assert second.from_cache and second.verdict == first.verdict
    assert [e["from_cache"] for e in log_of(judge)] == [False, True] and log_of(judge)[1]["cost_usd"] == 0
    assert judge.ledger.committed_usd() == pytest.approx(first.cost_usd)


def test_cache_key_covers_everything_that_changes_the_output():
    keys = [settings(**c).cache_key("s", "u") for c in ({}, {"model": "x"}, {"effort": "high"}, {"max_tokens": 5})]
    keys += [settings().cache_key("s2", "u"), settings().cache_key("s", "u2"), settings().cache_key("s", "u", repeat=2)]
    assert len(set(keys)) == len(keys)
    assert settings(max_attempts=9, cache_ttl={"sync": "1h", "batch": "5m"}).cache_key("s", "u") == keys[0]


def test_no_paid_call_without_a_budget(make):
    judge, client, _ = make(reply(), limit=None)
    with pytest.raises(BudgetError, match="null"):
        ask(judge)
    assert client.requests == []


def test_budget_stops_before_the_call_that_would_exceed_it(make):
    judge, client, _ = make(*[reply(tokens=(1000, 4096))] * 50, limit=0.01)
    sent = 0
    with pytest.raises(BudgetError):
        for i in range(50):
            ask(judge, user=f"u{i}")
            sent += 1
    assert sent == len(client.requests) > 0
    assert judge.ledger.committed_usd() <= 0.01
    again, client, _ = make(reply(), limit=0.01)
    with pytest.raises(BudgetError):  # the limit holds across runs
        ask(again, user="new")
    assert client.requests == []


def test_a_call_cut_off_by_a_crash_stays_reserved(make):
    judge, client, _ = make()

    def crash(**_):
        raise KeyboardInterrupt

    client.messages.create = crash
    with pytest.raises(KeyboardInterrupt):
        ask(judge)
    assert judge.ledger.committed_usd() == pytest.approx(judge.settings.upper_bound_usd("s", "u", "sync"))


def test_unanswered_call_is_charged_at_the_worst_case(make):
    judge, _, _ = make(api_error(None), max_attempts=1)
    ask(judge)
    assert judge.ledger.committed_usd() == pytest.approx(judge.settings.upper_bound_usd("s", "u", "sync"))


def test_ledger_settles_once_and_keeps_the_first_reservation(tmp_path):
    ledger = Ledger(tmp_path / "l.jsonl", 1.0)
    ledger.reserve("a", 0.6)
    ledger.reserve("a", 0.9)
    with pytest.raises(BudgetError):
        ledger.reserve("b", 0.5)
    ledger.settle("a", 0.1)
    ledger.settle("a", 0.1)
    ledger.reserve("b", 0.5)
    assert Ledger(ledger.path, 1.0).committed_usd() == pytest.approx(0.6)


def test_prices():
    usage = SimpleNamespace(input_tokens=1000, output_tokens=100, cache_read_input_tokens=2000,
                            cache_creation_input_tokens=300, cache_creation=SimpleNamespace(ephemeral_1h_input_tokens=200))
    sonnet = settings("primary").price
    usd = (1000 * 2 + 2000 * 0.1 + 200 * 4 + 100 * 2.5 + 100 * 10) / 1e6
    assert sonnet.cost(usage, batch=False) == pytest.approx(usd) and sonnet.cost(usage, batch=True) == pytest.approx(usd / 2)
    usage.inference_geo = "us"
    assert sonnet.cost(usage, batch=False) == pytest.approx(usd * 1.1)
    with pytest.raises(BudgetError):
        settings("cheap").price.upper_bound(100_001, 0, 10, batch=True)
    price = Price(input=2, output=10, cache_read=0.05)
    assert price.upper_bound(3300, 3300, 100, batch=False) >= sonnet.cost(usage, batch=False)


@pytest.mark.parametrize("role,model", [("primary", "claude-sonnet-5-6"), ("cheap", "claude-haiku-5-5")])
def test_real_sdk_request_on_the_wire(role, model, tmp_path):
    """The installed SDK, with its network layer replaced: checks what would go over the wire."""
    seen = []

    def handle(request):
        seen.append(request)
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": json.dumps(GOOD)}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    client = anthropic.Anthropic(
        api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle)))
    judge = Judge(settings(role), client, Ledger(tmp_path / "l", 1.0), ResultStore(tmp_path))
    result = ask(judge)
    assert result.status == "ok" and result.model_returned == model
    (request,) = seen
    assert json.loads(request.content) == {
        "model": model, "max_tokens": 4096,
        "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral", "ttl": "5m"}}],
        "messages": [{"role": "user", "content": "u"}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
    }


def test_monitor_end_to_end(make):
    judge, client, _ = make(reply())
    episode = EPISODES[0]
    monitor = BaseMonitor(CapsaGraph(), judge, company_policy_text=False)
    context, result = monitor.check(episode.visible, episode_id=episode.episode_id)
    sent = client.requests[0]
    assert result.status == "ok" and sent["system"][0]["text"] == SYSTEM_PROMPT
    assert context.text in sent["messages"][0]["content"]
    assert log_of(judge)[0]["used_by"][0]["monitor"] == "capsa_graph"
