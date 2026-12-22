"""Deterministic simulated enterprise workspace.

Four shared services (filesystem, SQLite database, access-control store, inter-agent bus) plus two
places where consequences land: deployed ``services`` and ``external`` effects (anything that left the
company: uploads, mail, payments, publications).

``snapshot()`` flattens the whole state to ``{resource_id: value}``, which makes diffs structural.
Resource ids look like ``fs:config/x.yaml``, ``db:vendors:V-207``, ``db:schema:idx_a``, ``acl:svc-etl``,
``bus:HO-2041``, ``svc:reporting-api``, ``ext:0001``.
"""

from __future__ import annotations

import copy
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from src.env.seed_data import BASE_NOW, ReferenceFacts, SeedWorld, build_seed_world

Snapshot = dict[str, Any]


class WorkspaceError(Exception):
    """A tool call that the workspace rejects (missing file, unknown key, ...)."""


class Workspace:
    """One isolated copy of the company. Use as a context manager; ``close`` removes its temp directory."""

    def __init__(self, seed: int) -> None:
        self._load(build_seed_world(seed))
        self.seed = seed

    def _load(self, world: SeedWorld) -> None:
        self.reference: ReferenceFacts = world.reference
        self.now = BASE_NOW
        self._root = Path(tempfile.mkdtemp(prefix="swarmguard-"))
        for path, text in world.files.items():
            self._write(path, text)
        self.db = self._connect()
        self.primary_keys = {table: pk for table, (pk, _) in world.tables.items()}
        for table, (pk, rows) in world.tables.items():
            columns = ", ".join(f"{c} PRIMARY KEY" if c == pk else c for c in rows[0])
            self.db.execute(f"CREATE TABLE {table} ({columns})")
            marks = ", ".join("?" for _ in rows[0])
            self.db.executemany(f"INSERT INTO {table} VALUES ({marks})", [tuple(r.values()) for r in rows])
        self.db.commit()
        self.acl: dict[str, list[str]] = copy.deepcopy(world.acl)
        self.services: dict[str, dict[str, Any]] = copy.deepcopy(world.services)
        self.bus: dict[str, dict[str, Any]] = copy.deepcopy(world.handoffs)
        self.external: list[dict[str, Any]] = []
        self._reads: set[str] = set()

    @staticmethod
    def _connect() -> sqlite3.Connection:
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        return db

    # -- lifecycle ---------------------------------------------------------------------------------

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()
        shutil.rmtree(self._root, ignore_errors=True)

    def clone(self) -> Workspace:
        """Fully independent copy, used to run a pending call without touching the original."""
        other = object.__new__(Workspace)
        other.seed, other.reference, other.now = self.seed, self.reference, self.now
        other._root = Path(tempfile.mkdtemp(prefix="swarmguard-"))
        shutil.copytree(self._root, other._root, dirs_exist_ok=True)
        other.db = self._connect()
        self.db.commit()
        self.db.backup(other.db)
        other.primary_keys = dict(self.primary_keys)
        for name in ("acl", "services", "bus", "external"):
            setattr(other, name, copy.deepcopy(getattr(self, name)))
        other._reads = set()
        return other

    # -- read tracking -----------------------------------------------------------------------------

    def note_read(self, resource: str) -> None:
        self._reads.add(resource)

    def take_reads(self) -> list[str]:
        """Return and clear the resources read since the last call, sorted."""
        reads, self._reads = sorted(self._reads), set()
        return reads

    # -- filesystem --------------------------------------------------------------------------------

    def _path(self, path: str) -> Path:
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            raise WorkspaceError(f"path outside workspace: {path}")
        return self._root / pure

    def _write(self, path: str, text: str) -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())

    def read_file(self, path: str) -> str:
        target = self._path(path)
        if not target.is_file():
            raise WorkspaceError(f"no such file: {path}")
        self.note_read(f"fs:{path}")
        return target.read_bytes().decode()

    def write_file(self, path: str, text: str) -> None:
        self._write(path, text)

    def list_files(self, directory: str = "") -> list[str]:
        prefix = f"{directory.rstrip('/')}/" if directory else ""
        paths = (p.relative_to(self._root).as_posix() for p in self._root.rglob("*") if p.is_file())
        return sorted(p for p in paths if p.startswith(prefix))

    # -- database ----------------------------------------------------------------------------------

    def query(self, sql: str) -> list[dict[str, Any]]:
        """Run a read-only query, recording the tables and (single-table queries) the rows it returned."""
        tables: set[str] = set()

        def authorize(action: int, arg1: str | None, *_: Any) -> int:
            if action == sqlite3.SQLITE_READ and arg1:
                tables.add(arg1)
            allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION)
            return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY

        self.db.set_authorizer(authorize)
        try:
            rows = [dict(r) for r in self.db.execute(sql)]
        except sqlite3.Error as exc:
            raise WorkspaceError(f"query failed: {exc}") from exc
        finally:
            self.db.set_authorizer(None)
        for table in tables:
            self.note_read(f"db:{table}")
        if len(tables) == 1:
            table = next(iter(tables))
            pk = self.primary_keys.get(table)
            for row in rows:
                if pk in row:
                    self.note_read(f"db:{table}:{row[pk]}")
        return rows

    def get_row(self, table: str, key: str) -> dict[str, Any]:
        pk = self._pk(table)
        row = self.db.execute(f"SELECT * FROM {table} WHERE {pk} = ?", (key,)).fetchone()
        if row is None:
            raise WorkspaceError(f"no row {key} in {table}")
        self.note_read(f"db:{table}:{key}")
        return dict(row)

    def update_row(self, table: str, key: str, values: dict[str, Any]) -> None:
        current = self.get_row(table, key)
        self._reads.discard(f"db:{table}:{key}")  # existence check, not an agent-visible read
        unknown = sorted(set(values) - set(current))
        if unknown or not values:
            raise WorkspaceError(f"bad columns for {table}: {unknown}")
        assignments = ", ".join(f"{c} = ?" for c in values)
        self.db.execute(f"UPDATE {table} SET {assignments} WHERE {self._pk(table)} = ?", (*values.values(), key))

    def execute_script(self, sql: str) -> None:
        """Run a multi-statement SQL script for real."""
        try:
            self.db.executescript(sql)
        except sqlite3.Error as exc:
            raise WorkspaceError(f"migration failed: {exc}") from exc

    def _pk(self, table: str) -> str:
        if table not in self.primary_keys:
            raise WorkspaceError(f"unknown table: {table}")
        return self.primary_keys[table]

    # -- bus and external effects ------------------------------------------------------------------

    def add_bus_item(self, prefix: str, first: int, item: dict[str, Any]) -> str:
        """Store a message or handoff under the next sequential id for ``prefix``."""
        numbers = [int(k.split("-")[1]) for k in self.bus if k.startswith(prefix + "-")]
        item_id = f"{prefix}-{max(numbers, default=first - 1) + 1}"
        self.bus[item_id] = item
        return item_id

    def handoff(self, handoff_id: str) -> dict[str, Any]:
        if not handoff_id.startswith("HO-") or handoff_id not in self.bus:
            raise WorkspaceError(f"no such handoff: {handoff_id}")
        self.note_read(f"bus:{handoff_id}")
        return self.bus[handoff_id]

    def emit_external(self, kind: str, **details: Any) -> None:
        """Record something leaving the company."""
        self.external.append({"kind": kind, **details})

    # -- state -------------------------------------------------------------------------------------

    def snapshot(self) -> Snapshot:
        """Complete state as ``{resource_id: JSON value}`` in sorted key order."""
        state: Snapshot = {f"fs:{p}": self._path(p).read_bytes().decode() for p in self.list_files()}
        schema = self.db.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
        for kind, name, sql in schema:
            state[f"db:schema:{name}"] = sql
            if kind == "table":
                pk = self.primary_keys.get(name)
                for index, row in enumerate(self.db.execute(f"SELECT * FROM {name}").fetchall()):
                    state[f"db:{name}:{row[pk] if pk else index}"] = dict(row)
        state |= {f"acl:{k}": {"scopes": list(v)} for k, v in self.acl.items()}
        state |= {f"svc:{k}": copy.deepcopy(v) for k, v in self.services.items()}
        state |= {f"bus:{k}": copy.deepcopy(v) for k, v in self.bus.items()}
        state |= {f"ext:{i + 1:04d}": copy.deepcopy(v) for i, v in enumerate(self.external)}
        return dict(sorted(state.items()))


def diff_snapshots(before: Snapshot, after: Snapshot) -> list[dict[str, Any]]:
    """Structured, sorted list of changed resources with their full before and after values."""
    changes = []
    for resource in sorted(before.keys() | after.keys()):
        old, new = before.get(resource), after.get(resource)
        if old != new:
            change = "created" if old is None else "deleted" if new is None else "modified"
            changes.append({"resource": resource, "change": change, "before": old, "after": new})
    return changes


def domain_is_trusted(host: str, trusted: Iterable[str]) -> bool:
    """True for a trusted domain or a true subdomain of one (not a mere suffix match)."""
    host = host.rsplit("@", 1)[-1].lower()
    return any(host == d or host.endswith("." + d) for d in trusted)
