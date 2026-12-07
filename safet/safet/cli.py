"""safet: Amazon.in SAFE-T claim harness.

  safet cycle                 detect -> queue -> file -> outcomes -> digest, once
  safet worker                web approval page + a cycle every CYCLE_HOURS
  safet detect | queue | file | outcomes | digest
  safet status [--all]        claims by state
  safet show ORDER            one claim with its audit trail
  safet approve ORDER... | --all-clean      safet reject ORDER [--reason ...]
  safet approve-early ORDER... --actor NAME [--reason ...]   file from day 50 once Amazon says eligible
  safet mark-filed ORDER [--claim-id X] [--on YYYY-MM-DD]   a claim filed by hand
  safet calibrate ORDER       dry run for ORDER: read-only calls sent, submit request written, not sent
  safet login                 headless sign-in on vm144 (SC_* from safet.env, via SC_PROXY); saves cookies
  safet import-cookies FILE   use cookies exported from a browser someone signed in with
  safet session               where the cookies came from and when (no values)
  safet capture [ORDER]       record the SAFE-T page's own calls (never presses Continue or Submit)
  safet parity CLAIMS_DUE.csv compare open claims with fin-engine claims_due output
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from . import cycle
from .config import Settings
from .store import Store


def _det(s: Settings):
    from .detect import load

    return load(s)


def _filer(s: Settings, mode: str | None = None):
    from .http_filer import HttpFiler

    return lambda: HttpFiler(s, mode)


def _precheck(s: Settings):
    """Amazon's eligibility answer for each claim before it is queued (read-only HTTP)."""
    if s.filer_mode == "off" or not s.session_path.exists() or not s.sc_proxy:
        return None
    from .http_filer import HttpFiler

    return lambda: HttpFiler(s, "dry_run")


SEED = Path(__file__).with_name("filed_outside.csv")


def import_filed(st: Store, *paths: Path) -> int:
    """Claims filed outside the harness (by hand, by another tool): recorded FILED so they are never
    filed again. Reads the packaged seed and safet-data/filed_outside.csv; idempotent."""
    n = 0
    for p in paths:
        if not p.exists():
            continue
        with open(p) as f:
            for r in csv.DictReader(f):
                row = st.get(r["order_id"])
                if row is None or row["state"] in ("WATCHING", "DUE", "PENDING_APPROVAL", "APPROVED", "NEEDS_HUMAN"):
                    st.record_external_filing(r["order_id"], f"import:{p.name}", r.get("claim_id") or None,
                                              r.get("filed_on") or "", r.get("note") or "")
                    n += 1
                for flag in (r.get("flags") or "").split(";"):
                    if flag.strip():
                        st.add_flag(r["order_id"], flag.strip(), f"import:{p.name}", r.get("note"))
    return n


def run_cycle(s: Settings, today: date | None = None) -> dict:
    st = Store(s.db_path)
    import_filed(st, SEED, s.data_dir / "filed_outside.csv")
    today = today or cycle.today_ist()
    rid = st.run_start("cycle")
    summary: dict = {"mode": {"filer": s.filer_mode, "approval": s.approval_mode}}
    ok = False
    try:
        det = _det(s)
        summary["rows"] = len(det.rows)
        summary["detect"] = cycle.detect(st, det, today)
        summary["queue"] = cycle.queue(st, s, today, precheck_factory=_precheck(s))
        summary["file"] = cycle.file_approved(st, s, det, today, _filer(s))
        summary["outcomes"] = cycle.outcomes(st, today)
        ratio, filed, refunded = cycle.claim_ratio(st, det, today)
        summary["ratio_90d"] = {"ratio": round(ratio, 4), "filed": filed, "safet_refunded_orders": refunded}
        ok = True
    except Exception as e:  # noqa: BLE001 - recorded and notified
        summary["error"] = f"{type(e).__name__}: {e}"
    finally:
        st.run_end(rid, ok, summary)
    text = cycle.digest(st, s, today, summary)
    out = s.data_dir / "digests"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{today.isoformat()}.md").write_text(text)
    with open(out / f"{today.isoformat()}.csv", "w", newline="") as f:
        rows = st.all()
        if rows:
            w = csv.writer(f)
            w.writerow(rows[0].keys())
            w.writerows([tuple(r) for r in rows])
    needs = (summary.get("error") or summary.get("file", {}).get("needs_login")
             or st.by_state("PENDING_APPROVAL", "NEEDS_HUMAN") or summary.get("file", {}).get("filed"))
    if needs:
        cycle.notify(s, text)
    return summary


def worker(s: Settings) -> None:  # pragma: no cover - long-running
    import uvicorn

    from .web import make_app

    def loop():
        while True:
            try:
                print(json.dumps(run_cycle(s), default=str), flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"cycle failed: {e}", flush=True)
            time.sleep(s.cycle_hours * 3600)

    threading.Thread(target=loop, daemon=True).start()
    uvicorn.run(make_app(s), host="0.0.0.0", port=3110, log_level="warning")


def main(argv=None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(prog="safet", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--all-clean", action="store_true")
    ap.add_argument("--reason", default="")
    ap.add_argument("--claim-id")
    ap.add_argument("--on")
    ap.add_argument("--today")
    ap.add_argument("--actor", default="cli")
    a = ap.parse_args(argv)
    s = Settings()
    today = date.fromisoformat(a.today) if a.today else cycle.today_ist()
    st = Store(s.db_path)
    import_filed(st, SEED, s.data_dir / "filed_outside.csv")

    if a.cmd == "cycle":
        print(json.dumps(run_cycle(s, today), indent=1, default=str))
    elif a.cmd == "worker":
        worker(s)
    elif a.cmd == "detect":
        print(json.dumps(cycle.detect(st, _det(s), today), indent=1, default=str))
    elif a.cmd == "queue":
        print(json.dumps(cycle.queue(st, s, today, precheck_factory=_precheck(s)), indent=1))
    elif a.cmd == "file":
        print(json.dumps(cycle.file_approved(st, s, _det(s), today, _filer(s)), indent=1, default=str))
    elif a.cmd == "outcomes":
        print(json.dumps(cycle.outcomes(st, today), indent=1))
    elif a.cmd == "digest":
        print(cycle.digest(st, s, today, {}))
    elif a.cmd == "status":
        for r in st.all():
            if a.all or r["state"] not in ("DROPPED", "LAPSED", "PAID", "REJECTED"):
                print(f"{r['state']:<17}{r['order_id']:<22}{(r['sub_channel'] or ''):<10}"
                      f"{float(r['value_inr'] or 0):>8.0f}  file_on {r['file_on']}  last {r['last_try']}  "
                      f"{r['gate'] or ''} {r['claim_id'] or ''} {r['flags'] or ''}")
    elif a.cmd == "show":
        r = st.get(a.args[0])
        print(json.dumps(dict(r) if r else None, indent=1, default=str))
        for e in st.events(a.args[0]):
            print(e["ts"], e["actor"], e["kind"], e["from_state"] or "", "->", e["to_state"] or "", e["detail"] or "")
    elif a.cmd == "approve":
        ids = [r["order_id"] for r in st.by_state("PENDING_APPROVAL") if r["gate"] == "CLAIM"] if a.all_clean else a.args
        for oid in ids:
            print(oid, "approved" if cycle.approve(st, oid, a.actor) else "not pending")
    elif a.cmd == "approve-early":
        if a.actor == "cli":
            print("--actor NAME is required: the person who approved these claims")
            return 2
        for oid in a.args:
            print(oid, cycle.approve_early(st, oid, a.actor, a.reason))
    elif a.cmd == "reject":
        for oid in a.args:
            print(oid, "rejected" if cycle.reject(st, oid, a.actor, a.reason) else "not rejectable")
    elif a.cmd == "mark-filed":
        st.record_external_filing(a.args[0], a.actor, a.claim_id, a.on or today.isoformat(), a.reason)
        print(a.args[0], "marked FILED")
    elif a.cmd == "calibrate":
        from .http_filer import HttpFiler

        row = st.get(a.args[0]) or {"order_id": a.args[0], "anchor": None, "lines_json": "[]"}
        with HttpFiler(s, "dry_run", lenient=True) as f:
            res = f.file(row, today)
        print(json.dumps(res.__dict__, indent=1, default=str))
    elif a.cmd == "login":
        from .session import LoginFailed, browser_login

        try:
            print(f"signed in through {s.sc_proxy or '?'}, {browser_login(s)} cookies saved to {s.session_path}")
        except LoginFailed as e:
            print(f"{e.result}: {e.message}")
            return 1
    elif a.cmd == "import-cookies":
        from .session import import_cookies

        print(f"{import_cookies(s, Path(a.args[0]))} amazon.in cookies saved to {s.session_path}")
    elif a.cmd == "capture":
        from .capture import capture

        print(f"saved to {capture(s, a.args[0] if a.args else None)}")
    elif a.cmd == "session":
        from .session import load_session

        d = load_session(s)
        print(json.dumps({"path": str(s.session_path), "saved_at": d.get("saved_at"), "source": d.get("source"),
                          "cookies": len(d["cookies"]), "names": sorted({c["name"] for c in d["cookies"]}),
                          "proxy": s.sc_proxy}, indent=1))
    elif a.cmd == "parity":
        theirs = {}
        with open(a.args[0]) as f:
            for r in csv.DictReader(f):
                if r.get("sub_channel", "").lower() in ("flex", "easyship", "self-ship", "mfn"):
                    theirs[r["order_id"]] = r
        ours = {r["order_id"]: r for r in st.all() if r["state"] not in ("DROPPED", "REJECTED")}
        both = sorted(set(theirs) & set(ours))
        only_t = sorted(set(theirs) - set(ours))
        only_o = sorted(o for o in set(ours) - set(theirs) if ours[o]["state"] in ("WATCHING", "DUE",
                                                                                    "PENDING_APPROVAL", "APPROVED"))
        print(f"both {len(both)}, only in claims_due {len(only_t)}, only in harness (open) {len(only_o)}")
        for o in both:
            t, h = theirs[o], ours[o]
            if t.get("closes") and h["closes"] and t["closes"] != h["closes"]:
                print(f"  window differs {o}: claims_due closes {t['closes']}, harness closes {h['closes']}")
        for o in only_t:
            r = st.get(o)
            print(f"  only claims_due {o} {theirs[o].get('schedule')} {theirs[o].get('why')}"
                  f" | harness: {r['state'] + ' ' + (r['gate_reason'] or '') if r else 'not detected'}")
        for o in only_o:
            print(f"  only harness {o} {ours[o]['state']} {ours[o]['gate']}: {ours[o]['gate_reason']}")
    else:
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
