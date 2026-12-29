"""SQL + state machine end to end against a fake Airbyte/Fivetran warehouse."""

from datetime import date, datetime, timedelta, timezone

import psycopg
import pytest
from fakewh import Wh
from safet.config import IST, Settings
from safet.store import Store
from safet.verify import Verify, parse_events

from safet import cycle, detect

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)  # 11:30 IST


def at_day(d: int, hour: int = 10) -> datetime:
    """Refund timestamp d days before TODAY (so TODAY is day d of the window)."""
    x = TODAY - timedelta(days=d)
    return datetime(x.year, x.month, x.day, hour, tzinfo=timezone.utc)


FLEX = [{"sku": "10001558-6XL"}]


@pytest.fixture
def wh(pg_dsn):
    with psycopg.connect(pg_dsn, autocommit=True) as c:
        w = Wh(c, NOW)
        # A: Flex, day 70, nothing came back -> CLAIM, due today. Refund row synced twice.
        w.sale("401-A", "1", "P10001558-6XL", "AFN"); w.refund("401-A", "1", "P10001558-6XL", "AFN", at_day(70), copies=2)
        w.uc("401-A", "AMAZON_FLEX_API", FLEX)
        # B: return received in UC -> no claim
        w.sale("402-B", "2", "P10001558-6XL", "AFN"); w.refund("402-B", "2", "P10001558-6XL", "AFN", at_day(70))
        w.uc("402-B", "AMAZON_FLEX_API", [{"sku": "10001558-6XL", "return_received": True}])
        # C: SAFE-T already paid (SERRAC on the order)
        w.sale("403-C", "3", "P10001558-6XL", "AFN"); w.refund("403-C", "3", "P10001558-6XL", "AFN", at_day(70))
        w.uc("403-C", "AMAZON_FLEX_API", FLEX)
        w.txn("Adjustment", "403-C", at_day(5), [], 707.03, "SERRACReimbursement")
        # D: day 60 -> watching
        w.sale("404-D", "4", "P10001558-6XL", "AFN"); w.refund("404-D", "4", "P10001558-6XL", "AFN", at_day(60))
        w.uc("404-D", "AMAZON_FLEX_API", FLEX)
        # E: FBA (no UC order) -> not SAFE-T
        w.sale("405-E", "5", "P10001558-6XL", "AFN"); w.refund("405-E", "5", "P10001558-6XL", "AFN", at_day(70))
        # F: Easy Ship, day 71, 2 units: one put away, one pickup still open -> CHECK_FIRST
        w.sale("406-F", "6", "10001558-6XL", "MFN"); w.refund("406-F", "6", "10001558-6XL", "MFN", at_day(71))
        w.uc("406-F", "AMAZON_EASYSHIP", [{"sku": "10001558-6XL", "item_code": "6", "return_open": True},
                                          {"sku": "10001558-6XL", "item_code": "6", "return_received": True}])
        # G: partial refund -> skip
        w.sale("407-G", "7", "P10001558-6XL", "AFN"); w.refund("407-G", "7", "P10001558-6XL", "AFN", at_day(70), price=200, tax=10)
        w.uc("407-G", "AMAZON_FLEX_API", FLEX)
        # H: day 80 -> lapsed
        w.sale("408-H", "8", "P10001558-6XL", "AFN"); w.refund("408-H", "8", "P10001558-6XL", "AFN", at_day(80))
        w.uc("408-H", "AMAZON_FLEX_API", FLEX)
        # I: refund at 20:00 UTC on day 70 = next IST day, still anchored on the UTC date
        w.sale("409-I", "9", "P10001558-6XL", "AFN"); w.refund("409-I", "9", "P10001558-6XL", "AFN", at_day(70, hour=20))
        w.uc("409-I", "AMAZON_FLEX_API", FLEX)
        # J: other reimbursement on the order -> no claim
        w.sale("410-J", "10", "P10001558-6XL", "AFN"); w.refund("410-J", "10", "P10001558-6XL", "AFN", at_day(70))
        w.uc("410-J", "AMAZON_FLEX_API", FLEX)
        w.txn("FBAInventoryReimbursement", "410-J", at_day(10),
              [{"contexts": [{"contextType": "ProductContext", "sku": "P10001558-6XL"}]}], 600, "CustomerReturn")
    return pg_dsn


@pytest.fixture
def s(tmp_path, wh):
    st = Settings()
    st.data_dir = tmp_path
    st.amazon_dsn = st.uc_dsn = wh
    st.verify_with_spapi = False
    return st


def test_sql_rows(s):
    det = detect.load(s, NOW)
    assert det.fresh
    by = {r["order_id"]: r for r in det.rows}
    a = by["401-A"]
    assert a["refund_principal"] == -900 and a["refund_tax"] == -45 and a["order_principal"] == 900  # no double count
    assert a["fulfillment_network"] == "AFN" and a["uc_items"][0]["channel"] == "AMAZON_FLEX_API"
    assert by["403-C"]["safet_paid"] == pytest.approx(707.03)
    assert by["402-B"]["uc_items"][0]["return_received"] is True
    assert by["406-F"]["uc_items"][0]["return_open"] is True
    assert by["410-J"]["reimbursements"][0]["amount"] == 600


def test_detect_and_queue(s):
    st = Store(s.db_path)
    det = detect.load(s, NOW)
    out = cycle.detect(st, det, TODAY)
    states = {r["order_id"]: r["state"] for r in st.all()}
    assert states == {"401-A": "DUE", "404-D": "WATCHING", "406-F": "DUE", "408-H": "LAPSED", "409-I": "DUE"}
    assert st.get("409-I")["anchor"] == (TODAY - timedelta(days=70)).isoformat()
    assert out["due"] == 3
    # re-running changes nothing
    cycle.detect(st, det, TODAY)
    assert {r["order_id"]: r["state"] for r in st.all()} == states

    q = cycle.queue(st, s, TODAY)  # manual mode: everything waits for a person
    assert q["pending"] == 3 and st.get("401-A")["state"] == "PENDING_APPROVAL"


def test_every_claim_waits_for_a_person_and_spapi_verify(s):
    s.verify_with_spapi = True
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    paid = {"409-I": Verify(ok=True, safet_claims=[{"claim_id": "X", "amount": 700}])}
    cycle.queue(st, s, TODAY, verifier=lambda o: paid.get(o, Verify(ok=True)))
    assert st.get("401-A")["state"] == "PENDING_APPROVAL"  # never approved by the harness itself
    assert st.get("406-F")["state"] == "PENDING_APPROVAL"
    assert st.get("409-I")["state"] == "DROPPED"  # SP-API knew before the warehouse


def test_spapi_failure_holds_the_claim(s):
    s.verify_with_spapi = True
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    cycle.queue(st, s, TODAY, verifier=lambda o: Verify(ok=False, error="throttled"))
    assert st.get("401-A")["state"] == "DUE"


def test_stale_source_blocks_promotion(s, wh):
    with psycopg.connect(wh, autocommit=True) as c:
        c.execute("update unicommerce.sale_order set _fivetran_synced = %s", (NOW - timedelta(days=3),))
    det = detect.load(s, NOW)
    assert not det.fresh and "unicommerce.sale_order" in det.stale[0]
    st = Store(s.db_path)
    cycle.detect(st, det, TODAY)
    assert st.get("401-A")["state"] == "WATCHING"


def test_return_arriving_later_drops_the_claim(s, wh):
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    with psycopg.connect(wh, autocommit=True) as c:
        c.execute("update unicommerce.sale_order_item set reverse_pickup_code='RPX' where sale_order_code='SO401-A'")
        c.execute("insert into unicommerce.sale_order_return values ('RPX','SO401-A','COMPLETE','PA','x',false,%s)", (NOW,))
    cycle.detect(st, detect.load(s, NOW), TODAY)
    assert st.get("401-A")["state"] == "DROPPED"


class FakeFiler:
    def __init__(self, results):
        self.results, self.calls = results, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def file(self, row, today, on_before_submit=None):
        from safet.http_filer import FileResult

        self.calls.append(row["order_id"])
        r = self.results.get(row["order_id"], "DRY_RUN_OK")
        if r in ("FILED", "CRASH") and on_before_submit:
            assert on_before_submit()
        if r == "CRASH":
            raise KeyboardInterrupt
        return FileResult(r, "ok", "CLM-1" if r == "FILED" else None, "/tmp/x")


def _approved(s):
    st = Store(s.db_path)
    det = detect.load(s, NOW)
    cycle.detect(st, det, TODAY)
    cycle.queue(st, s, TODAY)
    for o in ("401-A", "406-F", "409-I"):
        assert cycle.approve(st, o, "test")
    return st, det


def test_file_live(s):
    s.filer_mode = "live"
    st, det = _approved(s)
    f = FakeFiler({"401-A": "FILED", "406-F": "INELIGIBLE", "409-I": "NEEDS_HUMAN"})
    ist_noon = datetime(2026, 12, 7, 12, tzinfo=timezone.utc).astimezone(cycle.IST)
    out = cycle.file_approved(st, s, det, TODAY, lambda: f, sleep=lambda x: None, now_ist=ist_noon)
    assert out["filed"] == 1 and out["ineligible"] == 1
    a = st.get("401-A")
    assert a["state"] == "FILED" and a["claim_id"] == "CLM-1"
    assert st.get("406-F")["state"] == "INELIGIBLE"
    assert st.get("409-I")["state"] == "APPROVED"  # first failure: retry next run
    kinds = [(e["from_state"], e["to_state"]) for e in st.events("401-A") if e["kind"] == "transition"]
    assert ("APPROVED", "FILING") in kinds and ("FILING", "FILED") in kinds


def test_dry_run_never_submits_and_runs_once_a_day(s):
    st, det = _approved(s)
    f = FakeFiler({"401-A": "DRY_RUN_OK", "406-F": "DRY_RUN_OK", "409-I": "DRY_RUN_OK"})
    noon = datetime(2026, 12, 7, 12, 0, tzinfo=cycle.IST)
    cycle.file_approved(st, s, det, TODAY, lambda: f, sleep=lambda x: None, now_ist=noon)
    cycle.file_approved(st, s, det, TODAY, lambda: f, sleep=lambda x: None, now_ist=noon)
    assert sorted(f.calls) == ["401-A", "406-F", "409-I"]
    assert st.get("401-A")["state"] == "APPROVED"


def test_crash_mid_submit_never_resubmits(s):
    s.filer_mode = "live"
    st, det = _approved(s)
    noon = datetime(2026, 12, 7, 12, 0, tzinfo=cycle.IST)
    with pytest.raises(KeyboardInterrupt):
        cycle.file_approved(st, s, det, TODAY, lambda: FakeFiler({"401-A": "CRASH"}), sleep=lambda x: None,
                            now_ist=noon)
    assert st.get("401-A")["state"] == "FILING"
    f = FakeFiler({"406-F": "DRY_RUN_OK", "409-I": "DRY_RUN_OK"})
    cycle.file_approved(st, s, det, TODAY, lambda: f, sleep=lambda x: None, now_ist=noon)
    assert st.get("401-A")["state"] == "NEEDS_HUMAN" and "401-A" not in f.calls


def test_guards(s):
    st, det = _approved(s)
    night = datetime(2026, 12, 7, 23, 0, tzinfo=cycle.IST)
    out = cycle.file_approved(st, s, det, TODAY, lambda: FakeFiler({}), now_ist=night)
    assert out["blocked"] and "outside" in out["blocked"][0]
    # ratio guard: pretend we filed 5 claims this quarter against 6 SAFE-T refunded orders
    for i in range(5):
        st.record_external_filing(f"X{i}", "test", None, "2026-12-01")
    noon = datetime(2026, 12, 7, 12, 0, tzinfo=cycle.IST)
    out = cycle.file_approved(st, s, det, TODAY, lambda: FakeFiler({}), now_ist=noon)
    assert any("ratio" in b for b in out["blocked"])


def test_mark_filed_outside_harness(s):
    st = Store(s.db_path)
    st.record_external_filing("401-A", "rid", "50598-1", "2026-12-07", "filed by hand")
    cycle.detect(st, detect.load(s, NOW), TODAY)
    assert st.get("401-A")["state"] == "FILED"  # detection never reopens it


def test_outcomes_marks_paid(s):
    st = Store(s.db_path)
    st.record_external_filing("401-A", "rid", None, "2026-11-20")
    v = parse_events([{"FinancialEvents": {"SAFETReimbursementEventList": [
        {"PostedDate": "2026-12-05T04:44:46Z", "SAFETClaimId": "50598-32308-6517955",
         "ReimbursedAmount": {"CurrencyAmount": 707.03}}]}}])
    out = cycle.outcomes(st, TODAY, verifier=lambda o: v)
    r = st.get("401-A")
    assert out["paid"] == 1 and r["state"] == "PAID" and r["claim_id"] == "50598-32308-6517955"


def test_digest_mentions_pending(s):
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    cycle.queue(st, s, TODAY)
    text = cycle.digest(st, s, TODAY, {"x": 1})
    assert "Waiting for approval" in text and "401-A" in text


def test_import_filed_seed(s, tmp_path):
    from safet.cli import SEED, import_filed

    st = Store(s.db_path)
    p = tmp_path / "filed_outside.csv"
    p.write_text("order_id,claim_id,filed_on,note\n401-A,C-9,2026-12-01,by hand\n")
    assert import_filed(st, SEED, p) == 2
    assert import_filed(st, SEED, p) == 0  # idempotent
    cycle.detect(st, detect.load(s, NOW), TODAY)
    assert st.get("401-A")["state"] == "FILED" and st.get("401-A")["claim_id"] == "C-9"
    assert st.get("407-5545549-9353120")["state"] == "FILED"


def test_putaway_and_courier_signals(s, wh):
    with psycopg.connect(wh, autocommit=True) as c:
        w = Wh.__new__(Wh)
        w.c, w.now, w.n = c, NOW, 100
        # K: return status never moved but UC put the item into inventory -> no claim
        w.sale("411-K", "11", "P10001558-6XL", "AFN"); w.refund("411-K", "11", "P10001558-6XL", "AFN", at_day(70))
        w.uc("411-K", "AMAZON_FLEX_API", [{"sku": "10001558-6XL", "cir_inventory": "BAD_INVENTORY"}])
        # L: courier says RTO delivered to us long ago, nothing put away -> never reached us, claim
        w.sale("412-L", "12", "P10001558-6XL", "AFN"); w.refund("412-L", "12", "P10001558-6XL", "AFN", at_day(70))
        w.uc("412-L", "AMAZON_FLEX_API", [{"sku": "10001558-6XL", "rto_courier": True}])
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    assert st.get("411-K") is None
    l = st.get("412-L")
    assert l["gate"] == "CLAIM" and "courier scan says delivered" in l["gate_reason"]
    # the same RTO scan 3 days ago: wait for the warehouse to put it away
    with psycopg.connect(wh, autocommit=True) as c:
        c.execute("update unicommerce.rto_sale_order_item set _fivetran_synced = %s where sale_order_code = 'SO412-L'",
                  (NOW - timedelta(days=3),))
    st2 = Store(s.data_dir / "second.sqlite3")
    cycle.detect(st2, detect.load(s, NOW), TODAY)
    assert st2.get("412-L")["gate"] == "CHECK_FIRST"


def test_mixed_order_fba_line_is_not_a_safet_claim(s, wh):
    with psycopg.connect(wh, autocommit=True) as c:
        w = Wh.__new__(Wh)
        w.c, w.now, w.n = c, NOW, 200
        w.sale("413-M", "13", "P10001558-6XL", "AFN")  # Flex unit, kept
        w.sale("413-M", "14", "P10009999-XL", "AFN")   # FBA unit, refunded, never in UC
        w.refund("413-M", "14", "P10009999-XL", "AFN", at_day(70))
        w.uc("413-M", "AMAZON_FLEX_API", [{"sku": "10001558-6XL"}])
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    assert st.get("413-M") is None


def test_amazon_precheck_closes_delivered_and_existing_claims(s):
    """Amazon's eligibility answer runs before approval: a delivered (OTP handover) return or an
    existing claim never reaches the approval list; the rest carry Amazon's answer."""
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    f = FakeFiler({"401-A": "WAREHOUSE_CHECK", "406-F": "ALREADY_FILED", "409-I": "DRY_RUN_OK"})
    q = cycle.queue(st, s, TODAY, precheck_factory=lambda: f, sleep=lambda x: None)
    assert q["amazon_closed"] == 2 and q["pending"] == 1
    assert st.get("401-A")["state"] == "INELIGIBLE" and "WAREHOUSE_CHECK" in st.get("401-A")["flags"]
    assert st.get("406-F")["state"] == "FILED" and "FILED_ELSEWHERE" in st.get("406-F")["flags"]
    assert st.get("409-I")["state"] == "PENDING_APPROVAL"
    assert any("Amazon: eligible" in (e["detail"] or "") for e in st.events("409-I"))
    assert sorted(f.calls) == ["401-A", "406-F", "409-I"]


def test_amazon_precheck_needs_login_still_queues_for_a_person(s):
    st = Store(s.db_path)
    cycle.detect(st, detect.load(s, NOW), TODAY)
    f = FakeFiler({"401-A": "NEEDS_LOGIN", "406-F": "NEEDS_LOGIN", "409-I": "NEEDS_LOGIN"})
    cycle.queue(st, s, TODAY, precheck_factory=lambda: f, sleep=lambda x: None)
    assert len(f.calls) == 1  # stops asking Amazon after the first expired session
    assert {st.get(o)["state"] for o in ("401-A", "406-F", "409-I")} == {"PENDING_APPROVAL"}


def test_approved_claim_amazon_shows_delivered_is_not_filed(s):
    st, det = _approved(s)
    s.filer_mode = "live"
    f = FakeFiler({"401-A": "WAREHOUSE_CHECK", "406-F": "DRY_RUN_OK", "409-I": "DRY_RUN_OK"})
    cycle.file_approved(st, s, det, TODAY, lambda: f, verifier=lambda o: Verify(ok=True), sleep=lambda x: None,
                        now_ist=datetime(2026, 12, 7, 12, tzinfo=IST))
    assert st.get("401-A")["state"] == "INELIGIBLE" and "WAREHOUSE_CHECK" in st.get("401-A")["flags"]


def test_early_approval_files_from_day_50_once_amazon_says_eligible(s):
    """Rid, 2026-12-07: file the not-received claims without waiting for day 70. The approval is
    recorded up front; the claim still goes through Amazon's eligibility answer first."""
    st = Store(s.db_path)
    det = detect.load(s, NOW)
    cycle.detect(st, det, TODAY)
    assert st.get("404-D")["state"] == "WATCHING"  # day 60
    assert "--actor" not in cycle.approve_early(st, "404-D", "Rid", "chat 2026-12-07")
    assert cycle.approve_early(st, "406-F", "Rid").startswith("gate CHECK_FIRST")
    assert cycle.approve_early(st, "408-H", "Rid").startswith("state LAPSED")
    assert cycle.approve_early(st, "999-X", "Rid") == "not in the store"
    cycle.detect(st, det, TODAY)
    assert st.get("404-D")["state"] == "DUE"
    f = FakeFiler({"404-D": "DRY_RUN_OK", "401-A": "DRY_RUN_OK", "406-F": "DRY_RUN_OK", "409-I": "DRY_RUN_OK"})
    q = cycle.queue(st, s, TODAY, precheck_factory=lambda: f, sleep=lambda x: None)
    assert q["approved_early"] == 1
    assert st.get("404-D")["state"] == "APPROVED" and st.get("404-D")["approved_by"] == "Rid"
    assert st.get("401-A")["state"] == "PENDING_APPROVAL"  # no early approval: still waits for a person


def test_early_approval_not_before_amazon_window_or_when_amazon_unclear(s, wh):
    st = Store(s.db_path)
    det = detect.load(s, NOW)
    cycle.detect(st, det, TODAY - timedelta(days=11))  # 404-D on day 49: window not open
    cycle.approve_early(st, "404-D", "Rid")
    cycle.detect(st, det, TODAY - timedelta(days=11))
    assert st.get("404-D")["state"] == "WATCHING"
    cycle.detect(st, det, TODAY)
    f = FakeFiler({"404-D": "NEEDS_LOGIN"})
    cycle.queue(st, s, TODAY, precheck_factory=lambda: f, sleep=lambda x: None)
    assert st.get("404-D")["state"] == "PENDING_APPROVAL"  # Amazon didn't answer: a person decides
