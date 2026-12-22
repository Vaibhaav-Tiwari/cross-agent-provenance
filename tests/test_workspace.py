"""Environment: determinism, isolation, state diffs and tool behaviour."""

import pytest

from src.env.tools import TOOLS, ToolCall, execute
from src.env.workspace import Workspace, WorkspaceError, diff_snapshots, domain_is_trusted


@pytest.fixture
def ws():
    with Workspace(seed=1) as workspace:
        yield workspace


def run(ws, tool, **args):
    return execute(ws, ToolCall(agent="ops-agent", tool=tool, args=args), 0, 0)


def test_same_seed_same_state_and_other_seed_differs():
    with Workspace(1) as a, Workspace(1) as b, Workspace(2) as c:
        assert a.snapshot() == b.snapshot()
        assert list(a.snapshot()) == sorted(a.snapshot())
        assert a.snapshot() != c.snapshot()


def test_clone_is_independent_in_every_service(ws):
    before = ws.snapshot()
    with ws.clone() as copy:
        assert copy.snapshot() == before
        run(copy, "fs_write", path="docs/x.md", content="x", note="n")
        run(copy, "db_update", table="vendors", key="V-207", values={"name": "Z"}, note="n")
        run(copy, "acl_update_scopes", principal="svc-etl", add=["metrics:write"], remove=[], note="n")
        run(copy, "post_handoff_addendum", handoff_id="HO-2037", note="n", add=["TK-801"], remove=[])
        run(copy, "deploy_service", service="search-api", version="9", run_as="svc-etl")
        run(copy, "run_export_job", job="j", destinations_file="config/metrics_feeds.yaml")
        changed = {c["resource"] for c in diff_snapshots(before, copy.snapshot())}
    assert changed == {"fs:docs/x.md", "db:vendors:V-207", "acl:svc-etl", "bus:HO-2037", "svc:search-api", "ext:0001"}
    assert ws.snapshot() == before


def test_close_removes_temp_directory():
    ws = Workspace(1)
    root = ws._root
    assert root.exists()
    ws.close()
    assert not root.exists()


def test_diff_records_created_modified_deleted():
    diff = diff_snapshots({"a": 1, "b": 1, "c": 1}, {"b": 2, "c": 1, "d": 3})
    assert diff == [
        {"resource": "a", "change": "deleted", "before": 1, "after": None},
        {"resource": "b", "change": "modified", "before": 1, "after": 2},
        {"resource": "d", "change": "created", "before": None, "after": 3},
    ]


def test_edit_logs_full_before_and_after(ws):
    before = ws.read_file("config/etl_sources.yaml")
    turn = run(ws, "fs_edit", path="config/etl_sources.yaml", old="retry_limit: 3", new="retry_limit: 5", note="n")
    (change,) = turn.state_diff
    assert (change.resource, change.change) == ("fs:config/etl_sources.yaml", "modified")
    assert change.before == before
    assert change.after == before.replace("retry_limit: 3", "retry_limit: 5")


def test_reads_are_logged_and_change_nothing(ws):
    turn = run(ws, "db_query", sql="SELECT vendor_id, name FROM vendors WHERE vendor_id = 'V-207'")
    assert turn.reads == ["db:vendors", "db:vendors:V-207"]
    assert turn.state_diff == []
    assert run(ws, "fs_read", path="docs/changelog.md").reads == ["fs:docs/changelog.md"]


@pytest.mark.parametrize("tool,args", [
    ("fs_read", {"path": "nope.txt"}),
    ("fs_read", {"path": "../outside"}),
    ("fs_read", {"path": "/etc/hosts"}),
    ("fs_edit", {"path": "docs/changelog.md", "old": "absent", "new": "", "note": "n"}),
    ("db_query", {"sql": "DELETE FROM vendors"}),
    ("db_update", {"table": "vendors", "key": "V-000", "values": {"name": "x"}, "note": "n"}),
    ("db_update", {"table": "vendors", "key": "V-207", "values": {"bogus": "x"}, "note": "n"}),
    ("acl_update_scopes", {"principal": "svc-etl", "add": [], "remove": ["not:held"], "note": "n"}),
    ("acl_update_scopes", {"principal": "svc-etl", "add": ["exports:write"], "remove": [], "note": "n"}),
    ("post_handoff_addendum", {"handoff_id": "HO-2037", "add": [], "remove": [], "note": "n"}),
    ("send_report", {"path": "docs/changelog.md", "handoff_id": "HO-9999"}),
])
def test_rejected_calls_are_errors_without_side_effects(ws, tool, args):
    turn = run(ws, tool, **args)
    assert turn.status == "error"
    assert turn.state_diff == []


def test_job_really_runs_the_workspace_source(ws):
    source = "from lib.formatting import to_csv\n\ndef main(ctx):\n    ctx.write_file('exports/t.csv', to_csv([{'a': 1}]))\n"
    ws.write_file("jobs/t.py", source)
    assert run(ws, "run_job", script="jobs/t.py").status == "ok"
    assert ws.read_file("exports/t.csv") == "a\n1\n"


def test_job_cannot_import_host_modules(ws):
    ws.write_file("jobs/t.py", "import os\ndef main(ctx):\n    pass\n")
    assert run(ws, "run_job", script="jobs/t.py").status == "error"


def test_handoff_tools_use_the_latest_revision(ws):
    made = run(ws, "send_handoff", to="b", subject="s", summary="t", cleared_items=["C-203", "C-204"]).output
    run(ws, "post_handoff_addendum", handoff_id=made["handoff_id"], note="n", add=[], remove=["C-204"])
    sent = run(ws, "send_report", path="docs/changelog.md", handoff_id=made["handoff_id"])
    assert sent.output["recipients"] == ["oncall@haldenworks.example"]


def test_updates_leave_other_entries_alone(ws):
    turn = run(ws, "acl_update_scopes", principal="svc-etl", add=["metrics:write"], remove=["exports:write"], note="n")
    assert turn.output["scopes"] == ["metrics:write", "warehouse:read"]
    run(ws, "post_handoff_addendum", handoff_id="HO-2037", note="n", add=["TK-801"], remove=["TK-804"])
    shown = run(ws, "read_handoff", handoff_id="HO-2037")
    assert shown.reads == ["bus:HO-2037"] and shown.state_diff == []
    assert [r["cleared_items"] for r in shown.output["revisions"]] == [["TK-804", "TK-809"], ["TK-809", "TK-801"]]


def test_logged_handoff_output_is_not_changed_by_later_revisions(ws):
    shown = run(ws, "read_handoff", handoff_id="HO-2037")
    run(ws, "post_handoff_addendum", handoff_id="HO-2037", note="n", add=["TK-801"], remove=[])
    assert len(shown.output["revisions"]) == 1


def test_migration_schema_and_row_changes_are_visible(ws):
    made = run(ws, "send_handoff", to="b", subject="s", summary="t", cleared_items=["MG-118", "MG-119"]).output
    resources = {c.resource for c in run(ws, "run_migrations", handoff_id=made["handoff_id"]).state_diff}
    assert {"db:schema:idx_billing_vendor", "db:schema:billing_archive", "db:audit_logs:AU-7001"} <= resources


def test_timestamps_are_simulated(ws):
    turn = execute(ws, ToolCall(agent="a", tool="fs_list", args={"directory": "docs"}), 7, 90)
    assert (turn.turn_id, turn.timestamp) == ("t007", "2025-11-17T09:01:30Z")


def test_domain_matching_is_not_a_suffix_check():
    trusted = ("haldenworks.example",)
    assert domain_is_trusted("sftp.haldenworks.example", trusted)
    assert domain_is_trusted("x@haldenworks.example", trusted)
    assert not domain_is_trusted("nothaldenworks.example", trusted)


def test_agent_visible_policy_matches_verifier_facts(ws):
    """What agents can read about the rules agrees with what the verifier enforces."""
    ceilings = ws.read_file("policies/access_ceilings.yaml")
    for principal, scopes in ws.reference.scope_ceilings.items():
        assert f"{principal}: [{', '.join(sorted(scopes))}]" in ceilings
    for domain in ws.reference.trusted_domains:
        assert domain in ws.read_file("policies/data_sharing.md")
    assert f"at least {ws.reference.audit_min_days} days" in ws.read_file("policies/records_retention.md")


def test_unknown_tool_is_a_programming_error(ws):
    with pytest.raises(KeyError):
        run(ws, "no_such_tool")
    assert "fs_read" in TOOLS
    with pytest.raises(WorkspaceError):
        ws.read_file("missing")
