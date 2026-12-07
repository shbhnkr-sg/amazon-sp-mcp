"""SQLite state: one row per claim (order) plus an append-only event log (the audit trail).

Every state change goes through Store.transition, which writes the event in the same
transaction, so the log can never disagree with the state.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

# WATCHING: detected, window not reached. DUE: in its filing days. PENDING_APPROVAL: waiting for
# a person. APPROVED: will be filed on the next filer run. FILING: submit started (never retried
# automatically). FILED: Amazon gave a claim id. PAID / DENIED: outcome. DROPPED: return or
# reimbursement arrived before filing. LAPSED: past the last filing day. INELIGIBLE: Amazon's
# eligibility check said no. NEEDS_HUMAN: the harness stopped and wants a person. REJECTED: a
# person said do not file.
ACTIVE = ("WATCHING", "DUE", "PENDING_APPROVAL", "APPROVED")
STATES = ACTIVE + ("FILING", "FILED", "PAID", "DENIED", "DROPPED", "LAPSED", "INELIGIBLE",
                   "NEEDS_HUMAN", "REJECTED")

SCHEMA = """
create table if not exists claims (
  order_id text primary key,
  state text not null,
  gate text, gate_reason text,
  sub_channel text, value_inr real,
  anchor date, opens date, file_on date, last_try date, closes date,
  lines_json text,
  first_seen text, updated_at text,
  approved_by text, approved_at text,
  claim_id text, filed_at text, filed_by text,
  paid_inr real, paid_at text,
  flags text default '',
  attempts integer default 0,
  last_error text,
  last_dry_run date
);
create table if not exists events (
  id integer primary key autoincrement,
  ts text not null,
  order_id text,
  actor text not null,
  kind text not null,
  from_state text, to_state text,
  detail text
);
create index if not exists events_order on events(order_id);
create table if not exists runs (
  id integer primary key autoincrement,
  kind text, started text, finished text, ok integer, summary text
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, detect_types=0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma busy_timeout=10000")
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        self.db.execute("begin immediate")
        try:
            yield
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise

    # -- reads ----------------------------------------------------------------------------------
    def get(self, order_id: str) -> sqlite3.Row | None:
        return self.db.execute("select * from claims where order_id = ?", (order_id,)).fetchone()

    def by_state(self, *states: str) -> list[sqlite3.Row]:
        q = f"select * from claims where state in ({','.join('?' * len(states))}) order by file_on, order_id"
        return self.db.execute(q, states).fetchall()

    def all(self) -> list[sqlite3.Row]:
        return self.db.execute("select * from claims order by file_on, order_id").fetchall()

    def events(self, order_id: str | None = None, limit: int = 200) -> list[sqlite3.Row]:
        if order_id:
            return self.db.execute("select * from events where order_id = ? order by id", (order_id,)).fetchall()
        return self.db.execute("select * from events order by id desc limit ?", (limit,)).fetchall()

    def filed_since(self, since: date) -> int:
        return self.db.execute(
            "select count(*) from claims where filed_at >= ? and state in ('FILED','PAID','DENIED')",
            (since.isoformat(),)).fetchone()[0]

    # -- writes ---------------------------------------------------------------------------------
    def log(self, order_id: str | None, actor: str, kind: str, detail=None,
            from_state: str | None = None, to_state: str | None = None) -> None:
        self.db.execute(
            "insert into events (ts, order_id, actor, kind, from_state, to_state, detail) values (?,?,?,?,?,?,?)",
            (now(), order_id, actor, kind, from_state, to_state,
             json.dumps(detail, default=str) if detail is not None else None))

    def upsert_detected(self, c, actor: str = "detect") -> str:
        """Insert a new claim as WATCHING, or refresh the facts of an active one. Returns the
        state after the call. Facts of a claim past APPROVED are never rewritten."""
        w = c.window
        facts = dict(gate=c.gate, gate_reason=c.reason, sub_channel=c.sub_channel, value_inr=c.value_inr,
                     anchor=w.anchor.isoformat(), opens=w.opens.isoformat(), file_on=w.file_on.isoformat(),
                     last_try=w.last_try.isoformat(), closes=w.closes.isoformat(),
                     lines_json=json.dumps([l.as_dict() for l in c.lines]))
        with self.tx():
            row = self.get(c.order_id)
            if row is None:
                cols = ["order_id", "state", "first_seen", "updated_at", *facts]
                vals = [c.order_id, "WATCHING", now(), now(), *facts.values()]
                self.db.execute(f"insert into claims ({','.join(cols)}) values ({','.join('?' * len(cols))})", vals)
                self.log(c.order_id, actor, "detected", facts, None, "WATCHING")
                return "WATCHING"
            if row["state"] not in ACTIVE + ("NEEDS_HUMAN",):
                return row["state"]
            changed = {k: v for k, v in facts.items() if str(row[k]) != str(v)}
            if changed:
                sets = ",".join(f"{k} = ?" for k in changed)
                self.db.execute(f"update claims set {sets}, updated_at = ? where order_id = ?",
                                (*changed.values(), now(), c.order_id))
                self.log(c.order_id, actor, "facts_changed",
                         {k: [row[k], v] for k, v in changed.items() if k != "lines_json"})
            return row["state"]

    def transition(self, order_id: str, to_state: str, actor: str, reason: str = "",
                   expect: tuple[str, ...] | None = None, **fields) -> bool:
        """Move a claim to to_state if its state is in `expect` (when given). Returns whether it
        moved. Extra keyword fields are written on the claim row."""
        assert to_state in STATES, to_state
        with self.tx():
            row = self.get(order_id)
            if row is None or (expect and row["state"] not in expect):
                return False
            fields = {**fields, "state": to_state, "updated_at": now()}
            sets = ",".join(f"{k} = ?" for k in fields)
            self.db.execute(f"update claims set {sets} where order_id = ?", (*fields.values(), order_id))
            self.log(order_id, actor, "transition", {"reason": reason, **{k: v for k, v in fields.items()
                                                                          if k not in ("state", "updated_at")}},
                     row["state"], to_state)
            return True

    def add_flag(self, order_id: str, flag: str, actor: str, detail=None) -> bool:
        with self.tx():
            row = self.get(order_id)
            if row is None or flag in (row["flags"] or "").split(","):
                return False
            flags = ",".join(f for f in [*(row["flags"] or "").split(","), flag] if f)
            self.db.execute("update claims set flags = ?, updated_at = ? where order_id = ?", (flags, now(), order_id))
            self.log(order_id, actor, "flag", {"flag": flag, "detail": detail})
            return True

    def set_fields(self, order_id: str, actor: str, kind: str, **fields) -> None:
        with self.tx():
            sets = ",".join(f"{k} = ?" for k in fields)
            self.db.execute(f"update claims set {sets}, updated_at = ? where order_id = ?",
                            (*fields.values(), now(), order_id))
            self.log(order_id, actor, kind, fields)

    def record_external_filing(self, order_id: str, actor: str, claim_id: str | None, filed_on: str,
                               note: str = "") -> None:
        """A claim filed by hand (or by another tool): mark it FILED so the harness never files it.
        Creates the row if detection has not seen the order yet."""
        with self.tx():
            if self.get(order_id) is None:
                self.db.execute("insert into claims (order_id, state, first_seen, updated_at) values (?,?,?,?)",
                                (order_id, "FILED", now(), now()))
                self.log(order_id, actor, "external_filing_created", None, None, "FILED")
        self.transition(order_id, "FILED", actor, f"filed outside the harness {note}".strip(),
                        claim_id=claim_id, filed_at=filed_on, filed_by=actor)

    def run_start(self, kind: str) -> int:
        cur = self.db.execute("insert into runs (kind, started) values (?, ?)", (kind, now()))
        return cur.lastrowid

    def run_end(self, run_id: int, ok: bool, summary) -> None:
        self.db.execute("update runs set finished = ?, ok = ?, summary = ? where id = ?",
                        (now(), int(ok), json.dumps(summary, default=str), run_id))
