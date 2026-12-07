"""One harness cycle: detect -> queue (verify + approval policy) -> file -> outcomes -> digest.

Each step only moves claims forward through Store.transition, so a cycle can be re-run at any
time; running it twice in a row changes nothing the second time.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import rules
from .config import IST, LAST_TRY_DAY, Settings
from .store import ACTIVE, Store
from .verify import Verify, verify_order


def today_ist() -> date:
    return datetime.now(IST).date()


@dataclass
class Detection:
    rows: list[dict]
    stale: list[str] = field(default_factory=list)  # source tables older than the limit

    @property
    def fresh(self) -> bool:
        return not self.stale


# -- detect ------------------------------------------------------------------------------------
def detect(store: Store, det: Detection, today: date) -> dict:
    claims, dropped = rules.build_claims(det.rows)
    seen = set()
    out = {"claims": len(claims), "new": 0, "due": 0, "dropped": 0, "lapsed": 0, "paid": 0,
           "return_after_claim": 0, "stale": det.stale}
    for oid, c in claims.items():
        seen.add(oid)
        existed = store.get(oid) is not None
        state = store.upsert_detected(c)
        out["new"] += not existed
        phase = c.window.phase(today)
        if state in ACTIVE and phase == "LAPSED":
            out["lapsed"] += store.transition(oid, "LAPSED", "detect", f"past day {LAST_TRY_DAY}",
                                              expect=ACTIVE)
        elif state == "WATCHING" and phase == "DUE" and det.fresh:
            out["due"] += store.transition(oid, "DUE", "detect", f"day {c.window.day(today)} of the window",
                                           expect=("WATCHING",))
        elif state == "WATCHING" and phase == "HOLD" and det.fresh and early_approver(store, oid):
            # Amazon's window is open (day 50+) and a person chose not to wait for day 70
            out["due"] += store.transition(oid, "DUE", "detect", f"day {c.window.day(today)} of the window; "
                                           f"early filing approved by {early_approver(store, oid)}",
                                           expect=("WATCHING",))
        if state == "FILED" and c.dropped and any("received" in l.reason for l in c.dropped):
            out["return_after_claim"] += store.add_flag(oid, "RETURN_AFTER_CLAIM", "detect",
                                                        [l.reason for l in c.dropped])
    for oid, ds in dropped.items():
        if oid in seen:
            continue
        seen.add(oid)
        row = store.get(oid)
        if row is None:
            continue
        reasons = sorted({d.reason for d in ds})
        if row["state"] in ACTIVE + ("NEEDS_HUMAN",):
            out["dropped"] += store.transition(oid, "DROPPED", "detect", "; ".join(reasons),
                                               expect=ACTIVE + ("NEEDS_HUMAN",))
        elif row["state"] == "FILED":
            paid = [d for d in ds if d.reason.startswith("SAFE-T already paid") or d.reason.startswith("reimbursed")]
            if paid:
                amt = next((float(x) for d in paid for x in d.reason.split("Rs ")[1:2]), None)
                out["paid"] += store.transition(oid, "PAID", "detect", "; ".join(reasons), expect=("FILED",),
                                                paid_inr=amt, paid_at=today.isoformat())
            elif any("received" in d.reason for d in ds):
                out["return_after_claim"] += store.add_flag(oid, "RETURN_AFTER_CLAIM", "detect", reasons)
    # active claims whose order is still in the data but no longer has a SAFE-T line (a rule
    # changed, e.g. the line turned out to be FBA): retire them
    in_data = {r["order_id"] for r in det.rows}
    for row in store.by_state(*ACTIVE):
        if row["order_id"] in in_data and row["order_id"] not in seen:
            seen.add(row["order_id"])
            out["dropped"] += store.transition(row["order_id"], "DROPPED", "detect",
                                               "no SAFE-T line left on the order", expect=ACTIVE)
    # active claims that fell out of the data (beyond the lookback): lapse them once past due
    for row in store.by_state(*ACTIVE):
        if row["order_id"] not in seen and row["last_try"] and date.fromisoformat(row["last_try"]) < today:
            out["lapsed"] += store.transition(row["order_id"], "LAPSED", "detect", "past last filing day",
                                              expect=ACTIVE)
    return out


# -- early approval ----------------------------------------------------------------------------
EARLY = "EARLY_APPROVED"


def early_approver(store: Store, oid: str) -> str | None:
    """Who approved filing this claim before day 70, if anyone (the EARLY_APPROVED flag's actor)."""
    row = store.get(oid)
    if row is None or EARLY not in (row["flags"] or "").split(","):
        return None
    for e in reversed(store.events(oid)):
        if e["kind"] == "flag" and EARLY in (e["detail"] or ""):
            return e["actor"]
    return None


def approve_early(store: Store, oid: str, actor: str, note: str = "") -> str:
    """A person approves a claim ahead of time: it is filed from day 50 (Amazon's window opens)
    instead of day 70, once Amazon's eligibility answer says eligible. CLAIM gate only."""
    row = store.get(oid)
    if row is None:
        return "not in the store"
    if row["gate"] != rules.CLAIM:
        return f"gate {row['gate']}: needs a warehouse check first"
    if row["state"] not in ("WATCHING", "DUE", "PENDING_APPROVAL"):
        return f"state {row['state']}: nothing to approve"
    store.add_flag(oid, EARLY, actor, note or "approved before day 70")
    if row["state"] == "PENDING_APPROVAL" and not row["last_error"]:
        approve(store, oid, actor)
        return "approved"
    return f"approved early, waiting ({row['state']}, window opens {row['opens']})"


# -- queue -------------------------------------------------------------------------------------
def apply_amazon_answer(store: Store, oid: str, res, actor: str, expect: tuple) -> bool:
    """Outcomes of Amazon's eligibility answer that end a claim without filing. True if it ended."""
    if res.result == "WAREHOUSE_CHECK":
        store.transition(oid, "INELIGIBLE", actor, res.message, expect=expect, last_error=res.message)
        store.add_flag(oid, "WAREHOUSE_CHECK", actor, res.message)
        return True
    if res.result == "ALREADY_FILED":
        store.transition(oid, "FILED", actor, "Amazon says a claim already exists: " + res.message, expect=expect,
                         claim_id=res.claim_id, filed_by="unknown", filed_at=datetime.now(IST).date().isoformat())
        store.add_flag(oid, "FILED_ELSEWHERE", actor, res.message)
        return True
    if res.result == "INELIGIBLE":
        store.transition(oid, "INELIGIBLE", actor, res.message, expect=expect, last_error=res.message)
        return True
    return False


def _spapi_ok(store: Store, s: Settings, today: date, verifier, out: dict, row) -> bool:
    """Live SP-API recheck of one DUE claim. False when it ended or must wait for the next run."""
    oid = row["order_id"]
    if date.fromisoformat(row["last_try"]) < today:
        out["lapsed"] += store.transition(oid, "LAPSED", "queue", "past last filing day", expect=("DUE",))
        return False
    if not s.verify_with_spapi:
        return True
    v: Verify = verifier(oid)
    store.log(oid, "spapi", "verify", {"ok": v.ok, "error": v.error, "safet": v.safet_claims,
                                       "reimb": v.reimbursements, "refund_first_at": v.refund_first_at})
    if not v.ok:
        out["verify_failed"] += 1
        return False
    if v.already_paid:
        out["dropped"] += store.transition(oid, "DROPPED", "spapi", "Amazon already paid this order", expect=("DUE",))
        return False
    if v.refund_first_at and rules.anchor_date(v.refund_first_at) < date.fromisoformat(row["anchor"]):
        # Amazon's own debit date is earlier than the warehouse said: trust Amazon
        w = rules.Window(rules.anchor_date(v.refund_first_at))
        store.set_fields(oid, "spapi", "anchor_moved", anchor=w.anchor.isoformat(), opens=w.opens.isoformat(),
                         file_on=w.file_on.isoformat(), last_try=w.last_try.isoformat(), closes=w.closes.isoformat())
        if w.phase(today) == "LAPSED":
            out["lapsed"] += store.transition(oid, "LAPSED", "spapi", "anchor moved past the window", expect=("DUE",))
            return False
    return True


def queue(store: Store, s: Settings, today: date, verifier=verify_order, precheck_factory=None,
          sleep=time.sleep) -> dict:
    """DUE -> PENDING_APPROVAL after a live SP-API recheck and, with precheck_factory (the HTTP
    filer in dry_run), Amazon's own eligibility answer. Claims Amazon shows as delivered (OTP
    handover), already claimed or out of window end here and never reach the approval list; the
    rest carry Amazon's answer to the approver. A person approves every claim (Rid, 2026-12-07)."""
    out = {"pending": 0, "dropped": 0, "verify_failed": 0, "lapsed": 0, "amazon_closed": 0}
    rows = [r for r in store.by_state("DUE") if _spapi_ok(store, s, today, verifier, out, r)]
    mgr = checker = None
    try:
        for i, row in enumerate(rows):
            oid = row["order_id"]
            why = f"{row['gate']}: {row['gate_reason']}"
            if precheck_factory is None:
                out["pending"] += store.transition(oid, "PENDING_APPROVAL", "queue", why, expect=("DUE",))
                continue
            if mgr is None:
                mgr = precheck_factory()
                checker = mgr.__enter__()
            res = checker.file(store.get(oid), today)
            store.log(oid, "amazon", "eligibility", {"result": res.result, "message": res.message,
                                                     "audit": res.audit_dir})
            if apply_amazon_answer(store, oid, res, "amazon", ("DUE",)):
                out["amazon_closed"] += 1
            else:
                ok = res.result == "DRY_RUN_OK"
                note = "Amazon: eligible" if ok else f"Amazon check: {res.result} {res.message}"
                out["pending"] += store.transition(oid, "PENDING_APPROVAL", "queue", f"{why}; {note}",
                                                   expect=("DUE",), last_error=None if ok else note)
                by = early_approver(store, oid)
                if ok and by:  # approved ahead of time by a person, and Amazon says eligible
                    out["approved_early"] = out.get("approved_early", 0) + approve(store, oid, by)
            if res.result == "NEEDS_LOGIN":
                precheck_factory = None  # the rest go to a person without Amazon's answer
            elif i < len(rows) - 1:
                sleep(random.uniform(3, 8))
    finally:
        if mgr is not None:
            mgr.__exit__(None, None, None)
    return out


def approve(store: Store, order_id: str, actor: str) -> bool:
    return store.transition(order_id, "APPROVED", actor, "approved", expect=("PENDING_APPROVAL", "NEEDS_HUMAN"),
                            approved_by=actor, approved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def reject(store: Store, order_id: str, actor: str, reason: str = "") -> bool:
    return store.transition(order_id, "REJECTED", actor, reason or "rejected",
                            expect=("WATCHING", "DUE", "PENDING_APPROVAL", "APPROVED", "NEEDS_HUMAN"))


# -- guards ------------------------------------------------------------------------------------
def claim_ratio(store: Store, det: Detection, today: date) -> tuple[float, int, int]:
    """(ratio, claims filed in 90 days, SAFE-T refunded orders in 90 days)."""
    since = today - timedelta(days=90)
    refunded = set()
    n = rules.lines_per_order(det.rows)
    for r in det.rows:
        if r.get("first_refund_at") is None:
            continue
        ch = rules.gate_line(r, n[r["order_id"]]).sub_channel
        if ch in rules.SAFET_CHANNELS and rules.anchor_date(r["first_refund_at"]) >= since:
            refunded.add(r["order_id"])
    filed = store.filed_since(since)
    return (filed / len(refunded) if refunded else 0.0), filed, len(refunded)


def guards(store: Store, s: Settings, det: Detection, today: date, now_ist: datetime | None = None) -> list[str]:
    why = []
    now_ist = now_ist or datetime.now(IST)
    if s.filer_mode == "off":
        why.append("FILER_MODE=off")
    if not det.fresh:
        why.append("source data stale: " + ", ".join(det.stale))
    if not (s.business_hours[0] <= now_ist.hour < s.business_hours[1]):
        why.append(f"outside {s.business_hours[0]}:00-{s.business_hours[1]}:00 IST")
    ratio, filed, refunded = claim_ratio(store, det, today)
    if refunded and ratio > s.ratio_cap:
        why.append(f"claim ratio {ratio:.1%} ({filed}/{refunded} in 90 days) above cap {s.ratio_cap:.0%}")
    return why


# -- file --------------------------------------------------------------------------------------
def file_approved(store: Store, s: Settings, det: Detection, today: date, filer_factory,
                  verifier=verify_order, sleep=time.sleep, now_ist: datetime | None = None) -> dict:
    out = {"filed": 0, "dry_run": 0, "ineligible": 0, "needs_human": 0, "needs_login": False, "blocked": []}
    for row in store.by_state("FILING"):  # a crash mid-submit: never re-submit blindly
        store.transition(row["order_id"], "NEEDS_HUMAN", "filer",
                         "interrupted during submit: check Manage SAFE-T claims before re-filing",
                         expect=("FILING",))
        out["needs_human"] += 1
    for row in store.by_state("APPROVED"):
        if date.fromisoformat(row["last_try"]) < today:
            store.transition(row["order_id"], "LAPSED", "filer", "approved but past last filing day",
                             expect=("APPROVED",))
    blocked = guards(store, s, det, today, now_ist)
    if blocked:
        out["blocked"] = blocked
        return out
    todo = [r for r in store.by_state("APPROVED")
            if s.filer_mode == "live" or r["last_dry_run"] != today.isoformat()][: s.max_files_per_run]
    if not todo:
        return out
    with filer_factory() as filer:
        for i, row in enumerate(todo):
            oid = row["order_id"]
            if s.filer_mode == "live" and s.verify_with_spapi:
                v = verifier(oid)
                if not v.ok:
                    store.log(oid, "spapi", "verify_failed", {"error": v.error})
                    continue
                if v.already_paid:
                    store.transition(oid, "DROPPED", "spapi", "Amazon already paid this order", expect=("APPROVED",))
                    continue
            store.set_fields(oid, "filer", "attempt", attempts=(row["attempts"] or 0) + 1)
            res = filer.file(store.get(oid), today, on_before_submit=lambda oid=oid: store.transition(
                oid, "FILING", "filer", "submitting", expect=("APPROVED",)))
            detail = {"result": res.result, "message": res.message, "audit": res.audit_dir}
            store.log(oid, "filer", "file_attempt", detail)
            cur = store.get(oid)["state"]
            if res.result == "FILED":
                store.transition(oid, "FILED", "filer", res.message, expect=("FILING",), claim_id=res.claim_id,
                                 filed_at=today.isoformat(), filed_by="harness")
                out["filed"] += 1
            elif res.result == "DRY_RUN_OK":
                store.set_fields(oid, "filer", "dry_run", last_dry_run=today.isoformat())
                out["dry_run"] += 1
            elif apply_amazon_answer(store, oid, res, "filer", ("APPROVED", "FILING")):
                out["ineligible"] += res.result != "ALREADY_FILED"
            elif res.result == "NEEDS_LOGIN":
                out["needs_login"] = True
                store.log(oid, "filer", "needs_login", res.message)
                break  # every other claim would hit the same wall
            else:
                retry = cur == "APPROVED" and (row["attempts"] or 0) + 1 < 2 and \
                    date.fromisoformat(row["last_try"]) > today
                if not retry:
                    store.transition(oid, "NEEDS_HUMAN", "filer", res.message, expect=("APPROVED", "FILING"),
                                     last_error=res.message)
                    out["needs_human"] += 1
                else:
                    store.set_fields(oid, "filer", "will_retry", last_error=res.message)
            if i < len(todo) - 1:
                sleep(random.uniform(*s.pace_s))
    return out


# -- outcomes ----------------------------------------------------------------------------------
def outcomes(store: Store, today: date, verifier=verify_order, limit: int = 30) -> dict:
    """FILED claims 7+ days old without a payout: ask SP-API whether the SAFE-T payout landed."""
    out = {"checked": 0, "paid": 0}
    for row in store.by_state("FILED")[:limit]:
        if not row["filed_at"] or date.fromisoformat(row["filed_at"][:10]) > today - timedelta(days=7):
            continue
        v = verifier(row["order_id"])
        out["checked"] += 1
        if v.ok and v.safet_claims:
            amt = sum(x["amount"] for x in v.safet_claims)
            out["paid"] += store.transition(row["order_id"], "PAID", "spapi", "SAFE-T reimbursement posted",
                                            expect=("FILED",), paid_inr=amt, paid_at=today.isoformat(),
                                            claim_id=row["claim_id"] or v.safet_claims[0].get("claim_id"))
    return out


def digest(store: Store, s: Settings, today: date, summary: dict) -> str:
    rows = store.all()
    by = {}
    for r in rows:
        by.setdefault(r["state"], []).append(r)
    lines = [f"# SAFE-T harness, {today.isoformat()}", ""]
    lines.append("| State | Claims | Rs |")
    lines.append("|---|---|---|")
    for st in ("WATCHING", "DUE", "PENDING_APPROVAL", "APPROVED", "FILING", "NEEDS_HUMAN", "FILED", "PAID",
               "INELIGIBLE", "DROPPED", "LAPSED", "REJECTED", "DENIED"):
        if by.get(st):
            lines.append(f"| {st} | {len(by[st])} | {sum(float(r['value_inr'] or 0) for r in by[st]):,.0f} |")
    pend = by.get("PENDING_APPROVAL", [])
    if pend:
        lines += ["", f"## Waiting for approval ({s.public_url}/?t=...)"]
        for r in pend:
            left = (date.fromisoformat(r["last_try"]) - today).days
            urgent = " **URGENT**" if left <= 1 else ""
            lines.append(f"- {r['order_id']} Rs {r['value_inr']:.0f} {r['sub_channel']} {r['gate']}: "
                         f"{r['gate_reason']} (last day {r['last_try']}, {left} d left){urgent}")
    for st, title in (("NEEDS_HUMAN", "Needs a person"),):
        if by.get(st):
            lines += ["", f"## {title}"]
            lines += [f"- {r['order_id']}: {r['last_error'] or ''}" for r in by[st]]
    flagged = [r for r in rows if r["flags"]]
    if flagged:
        lines += ["", "## Flags"]
        lines += [f"- {r['order_id']} {r['state']}: {r['flags']}" for r in flagged]
    lines += ["", "## This run", "```", json.dumps(summary, indent=1, default=str), "```"]
    return "\n".join(lines)


def notify(s: Settings, text: str) -> None:
    if not s.webhook_url:
        return
    import httpx

    try:
        httpx.post(s.webhook_url, json={"text": text[:3500]}, timeout=10)
    except Exception:  # noqa: BLE001 - a failed notification must not fail the cycle
        pass
