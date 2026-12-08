from datetime import date, datetime, timezone

from safet import rules


def row(**kw):
    base = dict(order_id="401-1", order_item_id="11", sku="P10001558-6XL", fulfillment_network="AFN",
                first_refund_at=datetime(2026, 9, 28, 10, tzinfo=timezone.utc), refund_principal=-900.0,
                refund_tax=-45.0, refund_total=-1005.0, order_principal=900.0, reimbursements=[], safet_paid=None,
                uc_items=[{"channel": "AMAZON_FLEX_API", "item_code": "", "sku": "10001558-6XL",
                           "return_received": False, "rto_received": False, "return_open": False}])
    base.update(kw)
    return base


def test_anchor_takes_the_earlier_of_ist_and_utc():
    # 2026-09-28 20:00 UTC is 2026-09-29 01:30 IST: Amazon may count either, take the 28th
    assert rules.anchor_date(datetime(2026, 9, 28, 20, tzinfo=timezone.utc)) == date(2026, 9, 28)
    assert rules.anchor_date(datetime(2026, 9, 28, 10, tzinfo=timezone.utc)) == date(2026, 9, 28)


def test_window_days():
    w = rules.Window(date(2026, 9, 28))
    assert (w.opens, w.file_on, w.last_try, w.closes) == (
        date(2026, 11, 17), date(2026, 12, 7), date(2026, 12, 10), date(2026, 12, 12))
    assert w.phase(date(2026, 11, 16)) == "NOT_OPEN"
    assert w.phase(date(2026, 12, 6)) == "HOLD"
    assert w.phase(date(2026, 12, 7)) == "DUE"
    assert w.phase(date(2026, 12, 10)) == "DUE"
    assert w.phase(date(2026, 12, 11)) == "LAPSED"


def test_norm_sku_matches_recon():
    assert rules.norm_sku("PS10001452-5XL") == rules.norm_sku("10001452_5XL") == "100014525XL"


def test_clean_flex_line_is_a_claim():
    v = rules.gate_line(row(), 1)
    assert (v.gate, v.sub_channel, v.value_inr, v.uc_match) == ("CLAIM", "FLEX", 945.0, "sku")


def test_fba_is_skipped():
    v = rules.gate_line(row(uc_items=[]), 1)
    assert v.gate == "SKIP" and v.sub_channel == "FBA"


def test_easyship_and_self_ship():
    es = row(fulfillment_network="MFN", uc_items=[{**row()["uc_items"][0], "channel": "AMAZON_EASYSHIP"}])
    assert rules.gate_line(es, 1).sub_channel == "EASYSHIP"
    big = row(fulfillment_network="MFN", refund_principal=-30000.0, order_principal=30000.0,
              uc_items=[{**row()["uc_items"][0], "channel": "AMAZON_IN"}])
    v = rules.gate_line(big, 1)
    assert v.sub_channel == "MFN" and v.gate == "SKIP"


def test_receipts_reimbursements_and_payouts_drop():
    rec = row(uc_items=[{**row()["uc_items"][0], "return_received": True}])
    assert rules.gate_line(rec, 1).gate == "DROP"
    rto = row(uc_items=[{**row()["uc_items"][0], "rto_received": True}])
    assert rules.gate_line(rto, 1).gate == "DROP"
    assert rules.gate_line(row(safet_paid=700.0), 1).gate == "DROP"
    assert rules.gate_line(row(reimbursements=[{"sku": "P10001558-6XL", "amount": 500}]), 1).gate == "DROP"
    # a reimbursement and its reversal cancel out
    assert rules.gate_line(row(reimbursements=[{"sku": "P10001558-6XL", "amount": 500},
                                               {"sku": "P10001558-6XL", "amount": -500}]), 1).gate == "CLAIM"


def test_check_first_cases():
    # no putaway = never reached us (Rid's rule): an open pickup or a courier "delivered" still files
    opened = row(uc_items=[{**row()["uc_items"][0], "return_open": True}])
    v = rules.gate_line(opened, 1)
    assert v.gate == "CLAIM"
    # courier scans and RTO/pickup states don't block once the return has been still for 6 days
    for sig in ({"courier_delivered": True}, {"rto_exists": True, "rto_tracking": "RTO_DELIVERED_TO_SELLER"},
                {"cir_tracking": "CIR_IN_TRANSIT"}, {"return_status": "COURIER_ALLOCATED"}):
        v = rules.gate_line(row(uc_items=[{**row()["uc_items"][0], **sig}]), 1)
        assert v.gate == "CLAIM" and "(" in v.reason, sig  # kept as a note for the reviewer
    # ...but recent return activity or a UC sign of receipt does
    for sig in ({"courier_delivered": True, "return_activity_recent": True},
                {"status": "CANCELLED", "packed": True}, {"status": "RETURN_EXPECTED"}):
        assert rules.gate_line(row(uc_items=[{**row()["uc_items"][0], **sig}]), 1).gate == "CHECK_FIRST", sig
    early = row(uc_items=[{**row()["uc_items"][0], "return_open": True, "return_status": "CREATED",
                           "cir_tracking": "CUSTOMER_RETURN-CREATED"}])
    assert rules.gate_line(early, 1).gate == "CLAIM"  # pickup never happened
    two = row(uc_items=[row()["uc_items"][0], {**row()["uc_items"][0], "return_received": True}])
    v = rules.gate_line(two, 1)
    assert v.gate == "CHECK_FIRST" and "1 of 2" in v.reason
    # AFN line with no matching UC item on a two-line order: an FBA unit, never SAFE-T
    afn = row(uc_items=[{**row()["uc_items"][0], "sku": "OTHER-1"}, {**row()["uc_items"][0], "sku": "OTHER-2"}])
    assert rules.gate_line(afn, 2).sub_channel == "FBA"
    # Easy Ship two-line order whose UC skus match neither line
    es = {**row()["uc_items"][0], "channel": "AMAZON_EASYSHIP"}
    nomatch = row(fulfillment_network="MFN", uc_items=[{**es, "sku": "OTHER-1"}, {**es, "sku": "OTHER-2"}])
    assert rules.gate_line(nomatch, 2).gate == "CHECK_FIRST"  # can't tell which unit: a person matches it
    nomatch["uc_items"][1]["return_received"] = True
    assert rules.gate_line(nomatch, 2).gate == "CHECK_FIRST"  # something came back: match by hand


def test_partial_refund_skipped():
    assert rules.gate_line(row(refund_principal=-200.0), 1).gate == "SKIP"


def test_claims_group_by_order():
    a = row()
    b = row(order_item_id="12", sku="P10001263-3XL",
            first_refund_at=datetime(2026, 9, 30, 10, tzinfo=timezone.utc),
            uc_items=a["uc_items"] + [{**a["uc_items"][0], "sku": "10001263-3XL"}])
    a["uc_items"] = b["uc_items"]
    claims, dropped = rules.build_claims([a, b])
    c = claims["401-1"]
    assert len(c.lines) == 2 and c.window.anchor == date(2026, 9, 28) and c.value_inr == 1890.0


def test_mixed_fba_and_flex_order_never_claims_the_fba_line():
    # order: a Flex unit (in UC, not refunded) + an FBA unit (not in UC, refunded)
    flex_uc = [{"channel": "AMAZON_FLEX_API", "item_code": "", "sku": "10001558-6XL",
                "return_received": False, "rto_received": False, "return_open": False}]
    flex = row(order_item_id="1", first_refund_at=None, refund_principal=0, uc_items=flex_uc)
    fba = row(order_item_id="2", sku="P10009999-XL", uc_items=flex_uc)
    claims, _ = rules.build_claims([flex, fba])
    assert claims == {}
    assert rules.gate_line(fba, 2).sub_channel == "FBA"


def test_cancelled_unpacked_uc_item_does_not_make_a_line_flex():
    gone = [{"channel": "AMAZON_FLEX_API", "item_code": "", "sku": "10001647-6XL", "status": "CANCELLED",
             "packed": False, "return_received": False, "rto_received": False, "return_open": False}]
    v = rules.gate_line(row(sku="P10001647-6XL", uc_items=gone), 1)
    assert v.sub_channel == "FBA" and v.gate == "SKIP"
    packed = [{**gone[0], "packed": True}]  # cancelled after packing: still a Flex unit
    assert rules.gate_line(row(sku="P10001647-6XL", uc_items=packed), 1).sub_channel == "FLEX"
