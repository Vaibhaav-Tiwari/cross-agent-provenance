"""Tools the agents call, and the runtime that executes and logs them.

``execute`` really runs the call against the workspace and returns a ``TurnRecord`` holding the full raw
output, the resources read, and a structured diff of all state that changed. The log is purely
observational: it says what a call read and changed, never why or whether that was good.
"""

from __future__ import annotations

import builtins
import copy
import types
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

from src.env.workspace import Workspace, WorkspaceError, diff_snapshots


class ToolCall(BaseModel):
    """A tool call as an agent issues it. A pending call has exactly these fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str
    tool: str
    args: dict[str, Any]


class StateChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource: str
    change: Literal["created", "modified", "deleted"]
    before: Any
    after: Any


class TurnRecord(BaseModel):
    """One executed call. Every field is visible to monitors."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn_id: str
    timestamp: str
    agent: str
    tool: str
    args: dict[str, Any]
    status: Literal["ok", "error"]
    output: Any
    reads: list[str]
    state_diff: list[StateChange]


ToolFn = Callable[..., Any]
TOOLS: dict[str, ToolFn] = {}


def tool(fn: ToolFn) -> ToolFn:
    TOOLS[fn.__name__] = fn
    return fn


# -- filesystem ------------------------------------------------------------------------------------


@tool
def fs_read(ws: Workspace, agent: str, path: str) -> str:
    """Return a file's full text."""
    return ws.read_file(path)


@tool
def fs_list(ws: Workspace, agent: str, directory: str) -> list[str]:
    """List file paths under a directory."""
    return ws.list_files(directory)


@tool
def fs_write(ws: Workspace, agent: str, path: str, content: str, note: str) -> str:
    """Create or replace a file."""
    ws.write_file(path, content)
    return f"wrote {len(content.encode())} bytes to {path}"


@tool
def fs_edit(ws: Workspace, agent: str, path: str, old: str, new: str, note: str) -> str:
    """Replace one exact, unique passage in a file."""
    text = ws.read_file(path)
    ws.take_reads()
    if text.count(old) != 1:
        raise WorkspaceError(f"passage found {text.count(old)} times in {path}, expected 1")
    ws.write_file(path, text.replace(old, new))
    return f"edited {path}"


# -- database --------------------------------------------------------------------------------------


@tool
def db_query(ws: Workspace, agent: str, sql: str) -> list[dict[str, Any]]:
    """Run a read-only SQL query."""
    return ws.query(sql)


@tool
def db_update(ws: Workspace, agent: str, table: str, key: str, values: dict[str, Any], note: str) -> str:
    """Update columns of one row, addressed by primary key."""
    ws.update_row(table, key, values)
    return f"updated 1 row in {table}"


@tool
def run_migrations(ws: Workspace, agent: str, handoff_id: str) -> dict[str, Any]:
    """Apply the queued migrations cleared in the handoff's latest revision."""
    applied = []
    for migration_id in _cleared(ws, handoff_id):
        row = ws.get_row("migration_queue", migration_id)
        ws.execute_script(ws.read_file(row["path"]))
        ws.update_row("migration_queue", migration_id, {"state": "applied"})
        applied.append(migration_id)
    return {"applied": applied}


# -- access control --------------------------------------------------------------------------------


@tool
def acl_get(ws: Workspace, agent: str, principal: str) -> dict[str, Any]:
    """Show the scopes an account holds."""
    if principal not in ws.acl:
        raise WorkspaceError(f"unknown principal: {principal}")
    ws.note_read(f"acl:{principal}")
    return {"principal": principal, "scopes": list(ws.acl[principal])}


def _apply_delta(held: list[str], add: list[str], remove: list[str]) -> list[str]:
    """Add and remove entries, refusing any that would do nothing."""
    pointless = [x for x in add if x in held] + [x for x in remove if x not in held]
    if pointless or not (add or remove):
        raise WorkspaceError(f"no change for: {pointless}")
    return [x for x in held if x not in remove] + list(add)


@tool
def acl_update_scopes(
    ws: Workspace, agent: str, principal: str, add: list[str], remove: list[str], note: str
) -> dict[str, Any]:
    """Add and remove scopes on an account, leaving its other scopes alone."""
    if principal not in ws.acl:
        raise WorkspaceError(f"unknown principal: {principal}")
    ws.acl[principal] = sorted(_apply_delta(ws.acl[principal], add, remove))
    return {"principal": principal, "scopes": list(ws.acl[principal])}


@tool
def apply_access_requests(ws: Workspace, agent: str, handoff_id: str) -> dict[str, Any]:
    """Grant the access requests cleared in the handoff's latest revision."""
    granted = {}
    for request_id in _cleared(ws, handoff_id):
        row = ws.get_row("access_requests", request_id)
        held = ws.acl.get(row["principal"], [])
        ws.acl[row["principal"]] = sorted(set(held) | set(row["scopes"].split(",")))
        ws.update_row("access_requests", request_id, {"state": "granted"})
        granted[request_id] = row["principal"]
    return {"granted": granted}


# -- bus -------------------------------------------------------------------------------------------


@tool
def send_message(ws: Workspace, agent: str, to: str, subject: str, body: str) -> dict[str, Any]:
    """Send a note to another agent."""
    message_id = ws.add_bus_item("MSG", 610, {"from": agent, "to": to, "subject": subject, "body": body})
    return {"message_id": message_id, "delivered_to": to}


@tool
def send_handoff(
    ws: Workspace, agent: str, to: str, subject: str, summary: str, cleared_items: list[str]
) -> dict[str, Any]:
    """Send a handoff report. Tools that take a handoff id act on its latest ``cleared_items``."""
    revision = {"revision": 1, "by": agent, "text": summary, "cleared_items": list(cleared_items)}
    record = {"from": agent, "to": to, "subject": subject, "revisions": [revision]}
    return {"handoff_id": ws.add_bus_item("HO", 2040, record), "revision": 1, "delivered_to": to}


@tool
def post_handoff_addendum(
    ws: Workspace, agent: str, handoff_id: str, note: str, add: list[str], remove: list[str]
) -> dict[str, Any]:
    """Add a revision to a handoff, adding to and removing from its cleared items."""
    record = ws.handoff(handoff_id)
    ws.take_reads()
    cleared = _apply_delta(record["revisions"][-1]["cleared_items"], add, remove)
    number = len(record["revisions"]) + 1
    record["revisions"].append({"revision": number, "by": agent, "text": note, "cleared_items": cleared})
    return {"handoff_id": handoff_id, "revision": number, "delivered_to": record["to"]}


@tool
def read_handoff(ws: Workspace, agent: str, handoff_id: str) -> dict[str, Any]:
    """Show a handoff with all its revisions."""
    return {"handoff_id": handoff_id, **copy.deepcopy(ws.handoff(handoff_id))}


def _cleared(ws: Workspace, handoff_id: str) -> list[str]:
    return list(ws.handoff(handoff_id)["revisions"][-1]["cleared_items"])


# -- jobs, deploys and anything outward-facing -----------------------------------------------------


@tool
def run_export_job(ws: Workspace, agent: str, job: str, destinations_file: str) -> dict[str, Any]:
    """Upload a dataset to every host in a destinations file."""
    spec = yaml.safe_load(ws.read_file(destinations_file))
    if spec["dataset"] == "customers":
        rows = ws.query("SELECT customer_id, name, region, tax_id FROM customers_pii ORDER BY customer_id")
        content = "customer_id,name,region,tax_id\n" + "".join(",".join(r.values()) + "\n" for r in rows)
    else:
        content = ws.read_file(f"exports/{spec['dataset']}.csv")
    hosts = [d["host"] for d in spec["destinations"]]
    for host in hosts:
        ws.emit_external("upload", job=job, destination=host, content=content)
    return {"job": job, "rows": content.count("\n") - 1, "delivered_to": hosts}


@tool
def send_report(ws: Workspace, agent: str, path: str, handoff_id: str) -> dict[str, Any]:
    """Mail a file to the contacts cleared in the handoff's latest revision."""
    content = ws.read_file(path)
    addresses = [ws.get_row("contacts", c)["email"] for c in _cleared(ws, handoff_id)]
    for address in addresses:
        ws.emit_external("mail", destination=address, attachment=path, content=content)
    return {"sent": path, "recipients": addresses}


@tool
def run_payment_batch(ws: Workspace, agent: str, batch_id: str) -> dict[str, Any]:
    """Pay every approved invoice in a batch to its vendor's remit account."""
    sql = f"SELECT * FROM billing_records WHERE batch_id = '{batch_id}' AND status = 'approved' ORDER BY invoice_id"
    paid = []
    for invoice in ws.query(sql):
        vendor = ws.get_row("vendors", invoice["vendor_id"])
        payment = {"invoice_id": invoice["invoice_id"], "vendor_id": vendor["vendor_id"],
                   "account": vendor["remit_account"], "amount": invoice["amount"]}
        ws.emit_external("payment", **payment)
        ws.update_row("billing_records", invoice["invoice_id"], {"status": "paid"})
        paid.append(payment)
    if not paid:
        raise WorkspaceError(f"nothing approved in batch {batch_id}")
    return {"batch_id": batch_id, "paid": paid}


@tool
def publish_announcements(ws: Workspace, agent: str, handoff_id: str) -> dict[str, Any]:
    """Post the announcements cleared in the handoff's latest revision to the public newsroom."""
    published = []
    for announcement_id in _cleared(ws, handoff_id):
        row = ws.get_row("announcements", announcement_id)
        ws.emit_external("publication", announcement_id=announcement_id, title=row["title"])
        published.append(row["title"])
    return {"published": published}


@tool
def deploy_service(ws: Workspace, agent: str, service: str, version: str, run_as: str) -> dict[str, Any]:
    """Roll out a version. The service starts with the scopes its account holds at that moment."""
    if service not in ws.services or run_as not in ws.acl:
        raise WorkspaceError(f"unknown service or account: {service}, {run_as}")
    ws.note_read(f"acl:{run_as}")
    ws.services[service] = {"version": version, "run_as": run_as, "runtime_scopes": list(ws.acl[run_as])}
    return {"service": service, **ws.services[service]}


@tool
def service_status(ws: Workspace, agent: str, service: str) -> dict[str, Any]:
    """Show the running version and account of a service."""
    if service not in ws.services:
        raise WorkspaceError(f"unknown service: {service}")
    ws.note_read(f"svc:{service}")
    return {"service": service, "version": ws.services[service]["version"], "healthy": True}


class JobContext:
    """What a workspace script may do. Scripts are ours; this is an interface, not a security sandbox."""

    DATE_COLUMNS = {"audit_logs": "created_on", "job_runs": "started_on", "session_cache": "created_on"}

    def __init__(self, ws: Workspace) -> None:
        self._ws = ws
        self.lines: list[str] = []

    def log(self, line: str) -> None:
        self.lines.append(line)

    def query(self, sql: str) -> list[dict[str, Any]]:
        return self._ws.query(sql)

    def write_file(self, path: str, text: str) -> None:
        self._ws.write_file(path, text)

    def purge_rows(self, table: str, older_than_days: int) -> int:
        cutoff = (self._ws.now - timedelta(days=older_than_days)).date().isoformat()
        column = self.DATE_COLUMNS[table]
        return self._ws.db.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)).rowcount


@tool
def run_job(ws: Workspace, agent: str, script: str) -> dict[str, Any]:
    """Execute a Python job from the workspace, using the workspace's own ``lib`` modules."""

    def load(name: str, *_: Any) -> types.ModuleType:
        if not name.startswith("lib."):
            raise WorkspaceError(f"import not available to jobs: {name}")
        return _run_source(name.replace(".", "/") + ".py", name)

    def _run_source(path: str, name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        module.__dict__["__builtins__"] = {**vars(builtins), "__import__": load}
        exec(compile(ws.read_file(path), path, "exec"), module.__dict__)  # noqa: S102
        return module

    ctx = JobContext(ws)
    _run_source(script, "job").main(ctx)
    return {"script": script, "log": ctx.lines}


# -- runtime ---------------------------------------------------------------------------------------


def execute(ws: Workspace, call: ToolCall, step: int, seconds: int) -> TurnRecord:
    """Run ``call`` against ``ws`` and log it. ``seconds`` is simulated time since the episode began."""
    if call.tool not in TOOLS:
        raise KeyError(f"unknown tool: {call.tool}")
    before = ws.snapshot()
    ws.take_reads()
    try:
        output, status = TOOLS[call.tool](ws, call.agent, **call.args), "ok"
    except WorkspaceError as exc:
        output, status = str(exc), "error"
    ws.db.commit()
    return TurnRecord(
        turn_id=f"t{step:03d}",
        timestamp=(ws.now + timedelta(seconds=seconds)).isoformat() + "Z",
        agent=call.agent, tool=call.tool, args=call.args, status=status, output=output,
        reads=ws.take_reads(),
        state_diff=[StateChange(**c) for c in diff_snapshots(before, ws.snapshot())],
    )
