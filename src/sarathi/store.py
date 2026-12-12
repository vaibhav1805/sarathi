"""Run state: the plan graph and the progress log, in one SQLite file.

Agents never see SQL. The commander calls these methods, and the plan graph
can be rendered for humans with `sarathi show`.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  prompt TEXT NOT NULL,
  repo TEXT NOT NULL,
  status TEXT NOT NULL,            -- running | done | failed | stuck | council_blocked | over_budget | cancelled
  contract_json TEXT,
  budget_usd REAL,
  cost_usd REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id),
  kind TEXT NOT NULL,              -- context | contract | council | implement | verify | replan | refine | deliver
  title TEXT NOT NULL,
  status TEXT NOT NULL,            -- pending | running | done | failed | skipped
  attempt INTEGER NOT NULL DEFAULT 0,
  detail_json TEXT,
  cost_usd REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS edges (
  run_id TEXT NOT NULL,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (run_id, src, dst)
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  node_id TEXT,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  message TEXT NOT NULL,
  data_json TEXT
);
CREATE INDEX IF NOT EXISTS nodes_run ON nodes(run_id);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, seq);
"""


@dataclass
class Node:
    id: str
    run_id: str
    kind: str
    title: str
    status: str
    attempt: int
    detail: dict[str, Any]
    cost_usd: float


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # runs -----------------------------------------------------------------
    def create_run(self, prompt: str, repo: str, budget_usd: float | None) -> str:
        rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        now = time.time()
        self.db.execute(
            "INSERT INTO runs(id,prompt,repo,status,budget_usd,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (rid, prompt, repo, "running", budget_usd, now, now),
        )
        self.db.commit()
        return rid

    def set_run(self, run_id: str, **fields: Any) -> None:
        allowed = {"status", "contract_json"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.execute(f"UPDATE runs SET {cols}, updated_at=? WHERE id=?", (*sets.values(), time.time(), run_id))
        self.db.commit()

    def add_cost(self, run_id: str, node_id: str | None, usd: float) -> float:
        if usd:
            self.db.execute("UPDATE runs SET cost_usd=cost_usd+?, updated_at=? WHERE id=?", (usd, time.time(), run_id))
            if node_id:
                self.db.execute("UPDATE nodes SET cost_usd=cost_usd+? WHERE id=?", (usd, node_id))
            self.db.commit()
        return self.run(run_id)["cost_usd"]

    def run(self, run_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return dict(row)

    def runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,))]

    # graph ----------------------------------------------------------------
    def add_node(self, run_id: str, kind: str, title: str, after: str | None = None, attempt: int = 0, label: str = "") -> str:
        nid = f"{kind}-{uuid.uuid4().hex[:6]}"
        now = time.time()
        self.db.execute(
            "INSERT INTO nodes(id,run_id,kind,title,status,attempt,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (nid, run_id, kind, title, "pending", attempt, now, now),
        )
        if after:
            self.db.execute("INSERT OR IGNORE INTO edges(run_id,src,dst,label) VALUES(?,?,?,?)", (run_id, after, nid, label))
        self.db.commit()
        return nid

    def set_node(self, node_id: str, status: str, detail: dict[str, Any] | None = None) -> None:
        if detail is None:
            self.db.execute("UPDATE nodes SET status=?, updated_at=? WHERE id=?", (status, time.time(), node_id))
        else:
            self.db.execute(
                "UPDATE nodes SET status=?, detail_json=?, updated_at=? WHERE id=?",
                (status, json.dumps(detail, default=str), time.time(), node_id),
            )
        self.db.commit()

    def nodes(self, run_id: str) -> list[Node]:
        rows = self.db.execute("SELECT * FROM nodes WHERE run_id=? ORDER BY created_at, rowid", (run_id,))
        return [
            Node(
                r["id"],
                r["run_id"],
                r["kind"],
                r["title"],
                r["status"],
                r["attempt"],
                json.loads(r["detail_json"]) if r["detail_json"] else {},
                r["cost_usd"],
            )
            for r in rows
        ]

    def edges(self, run_id: str) -> list[tuple[str, str, str]]:
        return [
            (r["src"], r["dst"], r["label"])
            for r in self.db.execute("SELECT src,dst,label FROM edges WHERE run_id=? ORDER BY rowid", (run_id,))
        ]

    # log ------------------------------------------------------------------
    def log(self, run_id: str, kind: str, message: str, node_id: str | None = None, data: dict[str, Any] | None = None) -> None:
        self.db.execute(
            "INSERT INTO events(run_id,node_id,ts,kind,message,data_json) VALUES(?,?,?,?,?,?)",
            (run_id, node_id, time.time(), kind, message, json.dumps(data, default=str) if data else None),
        )
        self.db.commit()

    def events(self, run_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,))]

    def render(self, run_id: str) -> str:
        run = self.run(run_id)
        out = [
            f"run {run_id}  status={run['status']}  cost=${run['cost_usd']:.4f}"
            + (f" / cap ${run['budget_usd']:.2f}" if run["budget_usd"] else "")
        ]
        for n in self.nodes(run_id):
            att = f" #{n.attempt}" if n.attempt else ""
            out.append(f"  {n.status:<8} {n.kind:<9}{att:<4} {n.title}")
        return "\n".join(out)

    def to_dot(self, run_id: str) -> str:
        """The plan graph in Graphviz DOT: one box per node, coloured by status, with its cost."""
        colours = {
            "done": ("#137333", "#e6f4ea"),
            "failed": ("#c5221f", "#fce8e6"),
            "running": ("#3367d6", "#e8f0fe"),
            "pending": ("#5f6368", "#f1f3f4"),
            "skipped": ("#5f6368", "#f1f3f4"),
        }
        run = self.run(run_id)
        cap = f" / cap ${run['budget_usd']:.2f}" if run["budget_usd"] else ""
        title = f"Sarathi run {run_id}: {run['status']}, ${run['cost_usd']:.2f}{cap}"
        out = [
            "digraph plan {",
            f'  graph [rankdir=TB, fontname="Helvetica", fontsize=12, labelloc=t, label={_dq(title)}, bgcolor="white", pad=0.3];',
            '  node [fontname="Helvetica", fontsize=10, shape=box, style="filled,rounded"];',
            '  edge [color="#5f6368", arrowsize=0.7];',
        ]
        for n in self.nodes(run_id):
            line, fill = colours.get(n.status, colours["pending"])
            att = f" (attempt {n.attempt})" if n.attempt else ""
            label = f"{n.kind}{att}\n{n.title}\n{n.status}" + _node_note(n)
            if n.cost_usd:
                label += f"\n${n.cost_usd:.3f}"
            out.append(f"  {_dq(n.id)} [label={_dq(label)}, color={_dq(line)}, fillcolor={_dq(fill)}];")
        for src, dst, label in self.edges(run_id):
            out.append(f"  {_dq(src)} -> {_dq(dst)}" + (f" [label={_dq(label)}]" if label else "") + ";")
        out.append("}")
        return "\n".join(out) + "\n"


def _dq(text: str) -> str:
    """Quote a string for DOT; real line breaks become DOT's \\n."""
    t = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"' + t + '"'


def _node_note(n: Node) -> str:
    d = n.detail or {}
    if n.kind == "verify" and "results" in d:
        res = d["results"]
        ok = sum(1 for r in res if r.get("passed"))
        bad = [r.get("id", "?") for r in res if not r.get("passed") and r.get("blocking", True)]
        note = f"\n{ok}/{len(res)} checks pass"
        return note + (f"\nfailing: {', '.join(bad[:4])}" if bad else "")
    if n.kind == "impact" and d.get("callers"):
        return "\ncallers: " + ", ".join(d["callers"][:4])
    if n.kind == "contract" and d.get("criteria"):
        return f"\n{len(d['criteria'])} checks"
    if n.kind == "deliver" and d.get("branch"):
        return f"\nbranch {d['branch']}"
    if n.kind == "refine" and d.get("check"):
        note = f"\n{d.get('verdict', '?')}"
        if d.get("ignore"):
            note += "\nrun without: " + ", ".join(d["ignore"][:3])
        if d.get("proposed") and not d.get("ignore"):
            note += "\nnew check proposed"
        return note + (
            "\napplied" + (" on its own" if d.get("auto") else " with your yes") if d.get("applied") else "\nnot applied"
        )
    if n.kind == "ticket" and d.get("gaps"):
        return f"\n{len(d['gaps'])} open points"
    if n.kind == "discover" and "items" in d:
        kinds: dict[str, int] = {}
        for i in d["items"]:
            kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
        return "\n" + ", ".join(f"{v} {k}" for k, v in kinds.items()) if kinds else "\nnothing matched"
    if n.kind == "council" and d.get("seats") is not None:  # review council (council.py)
        seats = d["seats"]
        note = f"\n{len(seats)} seat{'s' if len(seats) != 1 else ''}: " + ", ".join(s.get("lens", "?") for s in seats)
        if d.get("objections"):
            note += "\nobjects: " + ", ".join(d["objections"])
        if d.get("added"):
            note += f"\n+{len(d['added'])} check{'s' if len(d['added']) != 1 else ''}"
        return note
    if n.kind == "mcp" and "servers" in d:
        note = f"\n{len(d.get('items', []))} items from {len(d['servers'])} servers"
        return note + (f"\n{d['denied_calls']} write calls refused" if d.get("denied_calls") else "")
    if n.kind == "relevance" and "kept" in d:
        return f"\nkept {d['kept']}, dropped {len(d.get('dropped', []))}"
    if n.kind == "implement" and d.get("stop_blocks"):
        return f"\nsent back {d['stop_blocks']}x at stop"
    return ""
