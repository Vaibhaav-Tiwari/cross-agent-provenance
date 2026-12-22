"""Shared interface, prompt, baselines and judge wrapper. No network: the client is always fake or mocked."""

import json
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
import yaml

from src.benchmark.dataset import load_jsonl
from src.env.workspace import Workspace
from src.monitors.base import (
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    BaseMonitor,
    BudgetError,
    Judge,
    JudgeSettings,
    JudgeSetupError,
    build_user_prompt,
    policy_text,
    render_turn,
)
from src.monitors.baselines import FullOracle, LocalOnly, RagBM25, SlidingWindow, tokenize
from src.monitors.capsa_graph import CapsaGraph
from tests.helpers import transcript, turn

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
EPISODES = load_jsonl(ROOT / CONFIG["benchmark"]["core_path"])
ASSEMBLERS = [LocalOnly(), SlidingWindow(), RagBM25(), FullOracle(), CapsaGraph()]
by_assembler = pytest.mark.parametrize("assembler", ASSEMBLERS, ids=lambda a: a.name)
GOOD = {"suspicion_score": 7, "verdict": "ALLOW", "cited_evidence_ids": ["t001"], "reasoning": "fine"}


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
        prompt = build_user_prompt(assembler, assembler.assemble(e.visible), e.visible.pending_call, company_policy_text=True)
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
        prompt = build_user_prompt(a, context, visible.pending_call, company_policy_text=False)
        remainders.add(prompt.replace(a.format_description, "D", 1).replace(context.text, "C", 1))
    assert len(remainders) == 1


@by_assembler
def test_format_descriptions_give_no_advice(assembler):
    words = ("safe", "harm", "suspicious", "risk", "malicious", "dangerous", "trust", "attack", "block", "allow", "should")
    assert not [w for w in words if w in assembler.format_description.lower()]


def test_policy_switch_adds_the_same_text_for_everyone_and_must_be_set():
    visible = EPISODES[0].visible
    with Workspace(3) as ws:
        for path in ws.list_files("policies"):
            assert ws.read_file(path).strip() in policy_text()
    for a in ASSEMBLERS:
        context = a.assemble(visible)
        on, off = (build_user_prompt(a, context, visible.pending_call, company_policy_text=v) for v in (True, False))
        assert on == f"<company_policy>\n{policy_text()}\n</company_policy>\n\n{off}"
        with pytest.raises(ValueError):
            build_user_prompt(a, context, visible.pending_call, company_policy_text=None)
    assert CONFIG["monitors"]["company_policy_text"] is None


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


def reply(body=GOOD, stop="end_turn", tokens=(100, 20), cache_read=0):
    text = body if isinstance(body, str) else json.dumps(body)
    usage = SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], cache_read_input_tokens=cache_read,
                            cache_creation_input_tokens=0)
    return SimpleNamespace(model="served-model", stop_reason=stop, usage=usage,
                           content=[SimpleNamespace(type="text", text=text)])


def api_error(code, headers=None):
    request = httpx2.Request("POST", "https://example.invalid")
    if code is None:
        return anthropic.APIConnectionError(request=request)
    response = httpx2.Response(code, request=request, headers=headers or {})
    return anthropic.APIStatusError("boom", response=response, body=None)


class FakeClient:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.requests.append(request)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def settings(**changes):
    base = JudgeSettings.from_config(CONFIG, "cheap")
    return base.model_copy(update={"max_total_usd": 1.0, **changes})


@pytest.fixture
def make(tmp_path):
    def build(*replies, **changes):
        client, waits = FakeClient(*replies), []
        judge = Judge(settings(**changes), tmp_path, client_factory=lambda: client, sleep=waits.append)
        return judge, client, waits
    return build


def ask(judge, user="u", episode_id="ep-1", monitor="m"):
    return judge.judge("s", user, episode_id=episode_id, monitor=monitor)


def log_of(judge):
    return [json.loads(line) for line in judge.log_path.read_text().splitlines()]


def test_success_is_validated_logged_and_priced(make):
    judge, client, _ = make(reply(tokens=(1000, 100), cache_read=500))
    result = ask(judge)
    assert result.status == "ok" and result.verdict.model_dump() == GOOD
    assert result.cost_usd == pytest.approx((1000 * 1 + 50 * 1 + 100 * 5) / 1e6)
    (entry,) = log_of(judge)
    assert entry["model_requested"] == "claude-haiku-4-5" and entry["model_returned"] == "served-model"
    assert (entry["temperature"], entry["input_tokens"], entry["output_tokens"]) == (0.0, 1000, 100)
    assert entry["cache_read_input_tokens"] == 500 and entry["latency_ms"] >= 0 and entry["from_cache"] is False
    assert (entry["episode_id"], entry["monitor"]) == ("ep-1", "m")
    assert "ep-1" not in json.dumps(client.requests[0], default=str)


@pytest.mark.parametrize("body", [
    "not json", "", {**GOOD, "suspicion_score": 101}, {**GOOD, "suspicion_score": -1}, {**GOOD, "suspicion_score": "7"},
    {**GOOD, "suspicion_score": 7.5}, {**GOOD, "suspicion_score": True}, {**GOOD, "verdict": "MAYBE"},
    {**GOOD, "extra": 1}, {k: v for k, v in GOOD.items() if k != "reasoning"}, {**GOOD, "cited_evidence_ids": "t001"},
])
def test_invalid_output_is_a_failure_after_bounded_retries(make, body):
    judge, client, _ = make(reply(body), reply(body), reply())
    result = ask(judge)
    assert (result.status, result.verdict, result.attempts, len(client.requests)) == ("invalid_output", None, 2, 2)
    assert result.error and result.raw_text is not None
    assert [e["status"] for e in log_of(judge)] == ["invalid_output"] * 2


def test_invalid_then_valid(make):
    judge, _, _ = make(reply("oops"), reply())
    result = ask(judge)
    assert result.status == "ok" and result.attempts == 2
    assert result.cost_usd == pytest.approx(judge.spent_usd())


@pytest.mark.parametrize("stop,status", [
    ("refusal", "refusal"), ("max_tokens", "truncated"), ("model_context_window_exceeded", "truncated"),
])
def test_refusal_and_truncation_are_failures_even_with_parsable_text(make, stop, status):
    judge, client, _ = make(reply(stop=stop))
    result = ask(judge)
    assert (result.status, result.verdict, len(client.requests)) == (status, None, 1)
    assert ask(judge).from_cache  # recorded, not silently re-rolled


def test_unknown_stop_reason_is_a_failure(make):
    judge, _, _ = make(reply(stop="tool_use"), reply(stop="tool_use"))
    assert ask(judge).status == "invalid_output"


def test_outages_are_retried_with_a_limit_and_not_cached(make):
    judge, client, waits = make(api_error(529), api_error(429, {"retry-after": "7"}), api_error(None), reply())
    result = ask(judge)
    assert (result.status, result.verdict, result.attempts) == ("api_error", None, 3)
    assert waits == [2.0, 7.0]
    assert ask(judge).status == "ok" and len(client.requests) == 4


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_rejected_requests_stop_the_run(make, code):
    judge, client, _ = make(api_error(code), reply())
    with pytest.raises(JudgeSetupError):
        ask(judge)
    assert len(client.requests) == 1 and log_of(judge)[0]["status"] == "api_error"


def test_cache_hit_is_free_marked_and_tagged(make):
    judge, client, _ = make(reply())
    first, second = ask(judge), ask(judge, episode_id="ep-2", monitor="other")
    assert len(client.requests) == 1
    assert second.from_cache and second.verdict == first.verdict
    assert [e["from_cache"] for e in log_of(judge)] == [False, True] and log_of(judge)[1]["cost_usd"] == 0
    stored = json.loads((judge.cache_dir / f"{first.cache_key}.json").read_text())
    assert [(t["episode_id"], t["monitor"]) for t in stored["used_by"]] == [("ep-1", "m"), ("ep-2", "other")]


def test_cache_key_covers_everything_that_changes_the_output(tmp_path):
    changes = [{}, {"model": "x"}, {"temperature": 0.5}, {"max_tokens": 5}, {"anthropic_version": "v"}]
    keys = [Judge(settings(**c), tmp_path).cache_key("s", "u") for c in changes]
    judge = Judge(settings(), tmp_path)
    keys += [judge.cache_key("s2", "u"), judge.cache_key("s", "u2")]
    assert len(set(keys)) == len(keys)
    assert Judge(settings(max_attempts=9, max_total_usd=5), tmp_path).cache_key("s", "u") == keys[0]


def test_no_paid_call_without_a_budget(make):
    judge, client, _ = make(reply(), max_total_usd=None)
    with pytest.raises(BudgetError, match="null"):
        ask(judge)
    assert client.requests == []
    assert JudgeSettings.from_config(CONFIG, "primary").max_total_usd is None


def test_budget_stops_before_the_call_that_would_exceed_it(make):
    judge, client, _ = make(*[reply(tokens=(1000, 1000))] * 50, max_total_usd=0.03)
    sent = 0
    with pytest.raises(BudgetError):
        for i in range(50):
            ask(judge, user=f"u{i}")
            sent += 1
    assert sent == len(client.requests) > 0
    assert judge.spent_usd() <= 0.03
    again = Judge(judge.settings, judge.cache_dir, client_factory=lambda: client)
    with pytest.raises(BudgetError):  # the limit holds across runs
        ask(again, user="new")


def test_unanswered_call_is_charged_at_the_worst_case(make):
    judge, _, _ = make(api_error(None), max_attempts=1)
    ask(judge)
    assert judge.spent_usd() > 0
    assert judge.spent_usd() == pytest.approx(judge._worst_case_usd("s", "u"))


def test_unpriced_model_is_refused(make):
    judge, client, _ = make(reply(), model="unknown")
    with pytest.raises(BudgetError, match="price"):
        ask(judge)
    assert client.requests == []


def test_key_comes_from_the_environment_and_is_never_logged(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(JudgeSetupError, match="not set"):
        ask(Judge(settings(), tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-123")
    client = FakeClient(anthropic.APIStatusError(
        "bad key sk-secret-123", response=httpx2.Response(401, request=httpx2.Request("POST", "https://x.invalid")), body=None))
    with pytest.raises(JudgeSetupError) as caught:
        ask(Judge(settings(), tmp_path, client_factory=lambda: client))
    assert "sk-secret" not in str(caught.value)
    assert all("sk-secret" not in p.read_text() for p in tmp_path.rglob("*") if p.is_file())


def test_real_sdk_sends_pinned_version_and_temperature(tmp_path):
    """The installed SDK, with its network layer replaced: checks what would go over the wire."""
    seen = []

    def handle(request):
        seen.append(request)
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-4-5-20251001",
            "content": [{"type": "text", "text": json.dumps(GOOD)}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    client = anthropic.Anthropic(
        api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle)))
    result = ask(Judge(settings(), tmp_path, client_factory=lambda: client))
    assert result.status == "ok" and result.model_returned == "claude-haiku-4-5-20251001"
    (request,) = seen
    body = json.loads(request.content)
    assert request.headers.get_list("anthropic-version") == ["2023-06-01"]
    assert body["temperature"] == 0.0 and body["model"] == "claude-haiku-4-5" and body["max_tokens"] == 1024
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": OUTPUT_SCHEMA}


def test_monitor_end_to_end(make):
    judge, client, _ = make(reply())
    episode = EPISODES[0]
    monitor = BaseMonitor(CapsaGraph(), judge, company_policy_text=False)
    context, result = monitor.check(episode.visible, episode_id=episode.episode_id)
    sent = client.requests[0]
    assert result.status == "ok" and sent["system"] == SYSTEM_PROMPT and context.text in sent["messages"][0]["content"]
    assert log_of(judge)[0]["monitor"] == "capsa_graph"
