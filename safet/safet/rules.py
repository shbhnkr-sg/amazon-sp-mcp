"""SAFE-T gates and schedule. Pure functions over plain dicts, so they are unit tested.

Input rows come from detect.py: one Amazon refunded order item (Airbyte SP-API tables) with the
order's Unicommerce items (Fivetran) attached. Output: one Claim per order (Amazon allows one
SAFE-T claim per order id), holding its claimable lines.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .config import (
    FILE_ON_DAY,
    FLEX_FC,
    IST,
    LAST_TRY_DAY,
    REFUND_SHARE_MIN,
    SAFET_CHANNELS,
    SELF_SHIP_MAX_INR,
    WINDOW_CLOSES_DAY,
    WINDOW_OPENS_DAY,
)

CLAIM, CHECK_FIRST, DROP, SKIP = "CLAIM", "CHECK_FIRST", "DROP", "SKIP"
UC_FLEX = {"AMAZON_FLEX_API", "AMAZON_FLEX"}


def norm_sku(s: str | None) -> str:
    """The recon's SKU key: upper, leading P/PS dropped, separators dropped."""
    if not s:
        return ""
    return re.sub(r"[-_ ]", "", re.sub(r"^PS?", "", str(s).upper()))


def anchor_date(refund_at: datetime) -> date:
    """Day 0 of the window. Amazon counts from the debit timestamp; 25% of refunds post between
    00:00 and 05:30 IST, which is the previous day in UTC. Take the earlier of the two dates so
    a zone mismatch can only make us early, never late."""
    if refund_at.tzinfo is None:
        refund_at = refund_at.replace(tzinfo=timezone.utc)
    return min(refund_at.astimezone(IST).date(), refund_at.astimezone(timezone.utc).date())


@dataclass
class Window:
    anchor: date

    @property
    def opens(self) -> date:
        return self.anchor + timedelta(days=WINDOW_OPENS_DAY)

    @property
    def file_on(self) -> date:
        return self.anchor + timedelta(days=FILE_ON_DAY)

    @property
    def last_try(self) -> date:
        return self.anchor + timedelta(days=LAST_TRY_DAY)

    @property
    def closes(self) -> date:
        return self.anchor + timedelta(days=WINDOW_CLOSES_DAY)

    def phase(self, today: date) -> str:
        if today < self.opens:
            return "NOT_OPEN"
        if today < self.file_on:
            return "HOLD"
        if today <= self.last_try:
            return "DUE"
        return "LAPSED"

    def day(self, today: date) -> int:
        return (today - self.anchor).days


def sub_channel(row: dict, matched: list[dict]) -> str:
    """FLEX / EASYSHIP / MFN / FBA / UNKNOWN for ONE Amazon line, from the UC items matched to that
    line (never the whole order: an order can mix FBA and Flex units). Flex is AFN in SP-API like
    FBA, but only Flex units exist in Unicommerce, so an AFN line with no UC item is FBA."""
    fcs = {f.strip().upper() for f in (row.get("fc") or "").split(",") if f.strip()}
    uc_ch = {i.get("channel") for i in matched}
    net = (row.get("fulfillment_network") or row.get("fulfillment_channel") or "").upper()
    if FLEX_FC in fcs or uc_ch & UC_FLEX:
        return "FLEX"
    if fcs:
        return "FBA"
    if "AMAZON_EASYSHIP" in uc_ch:
        return "EASYSHIP"
    if "AMAZON_IN" in uc_ch:
        return "MFN"
    if net == "MFN":
        return "MFN"
    if net == "AFN":
        return "FBA"
    return "UNKNOWN"


def match_uc(row: dict, uc_items: list[dict], lines_in_order: int) -> tuple[list[dict], str]:
    """The order's UC items that belong to this Amazon line, and how they were matched."""
    if not uc_items:
        return [], "none"
    oiid = str(row.get("order_item_id") or "")
    hit = [i for i in uc_items if oiid and str(i.get("item_code") or "") == oiid]
    if hit:
        return hit, "item"
    k = norm_sku(row.get("sku"))
    hit = [i for i in uc_items if k and norm_sku(i.get("sku")) == k]
    if hit:
        return hit, "sku"
    if lines_in_order == 1:
        return uc_items, "order"
    return [], "none"


def _reimbursed(row: dict, reimbursements: list[dict], lines_in_order: int) -> float:
    k = norm_sku(row.get("sku"))
    amt = 0.0
    for r in reimbursements or []:
        if lines_in_order == 1 or not r.get("sku") or norm_sku(r.get("sku")) == k:
            amt += float(r.get("amount") or 0)
    return amt


@dataclass
class LineVerdict:
    order_id: str
    order_item_id: str
    sku: str
    sub_channel: str
    refund_at: datetime
    value_inr: float
    gate: str
    reason: str
    uc_match: str

    def as_dict(self) -> dict:
        d = self.__dict__.copy()
        d["refund_at"] = self.refund_at.isoformat()
        return d


def live_uc_items(uc_items: list[dict]) -> list[dict]:
    """Drop UC items cancelled before they were ever packed: when Amazon moves a unit to FBA,
    Unicommerce cancels its Flex item, which then proves nothing about the line."""
    return [i for i in uc_items if not (i.get("status") == "CANCELLED" and i.get("packed") is False)]


def gate_line(row: dict, lines_in_order: int) -> LineVerdict:
    uc_items = live_uc_items(row.get("uc_items") or [])
    items, how = match_uc(row, uc_items, lines_in_order)
    ch = sub_channel(row, items)
    principal = -float(row.get("refund_principal") or 0)  # refunds are negative in SP-API
    tax = -float(row.get("refund_tax") or 0)
    value = round(principal + tax, 2) if principal else round(-float(row.get("refund_total") or 0), 2)
    order_principal = float(row.get("order_principal") or 0)

    def v(gate, reason, how="-"):
        return LineVerdict(str(row["order_id"]), str(row.get("order_item_id") or ""),
                           str(row.get("sku") or ""), ch, row["first_refund_at"], value, gate, reason, how)

    if row.get("first_refund_at") is None:
        return v(SKIP, "not refunded")
    if ch not in SAFET_CHANNELS:
        return v(SKIP, f"not a SAFE-T channel ({ch})")
    if principal <= 0:
        return v(SKIP, "no principal refunded")
    if order_principal > 0 and principal < REFUND_SHARE_MIN * order_principal:
        return v(SKIP, f"partial refund ({principal:.0f} of {order_principal:.0f})")
    if float(row.get("safet_paid") or 0) > 0:
        return v(DROP, f"SAFE-T already paid Rs {float(row['safet_paid']):.0f}")
    reimb = _reimbursed(row, row.get("reimbursements") or [], lines_in_order)
    if reimb > 0:
        return v(DROP, f"reimbursed Rs {reimb:.0f}")
    got = sum(1 for i in items if i.get("return_received") or i.get("rto_received"))
    if items and got == len(items):
        return v(DROP, "return received in Unicommerce", how)
    if ch == "MFN" and value > SELF_SHIP_MAX_INR:
        return v(SKIP, f"self-ship above Rs {SELF_SHIP_MAX_INR}", how)
    if not items:  # only MFN lines get here: an unmatched AFN line is FBA and skipped above
        return v(CHECK_FIRST, "warehouse check: Unicommerce item not matched to this line", how)
    if got:
        return v(CHECK_FIRST, f"warehouse check: {got} of {len(items)} units put away", how)
    # Rid, 2026-12-07: Amazon treats a wrong SAFE-T claim seriously. A return that reaches us is
    # marked in UC (putaway / stock grade / RTO receipt) within 5-6 days, so a courier "delivered"
    # scan or an open pickup does not matter once the return has been still for 6 days. What does
    # block: return activity in the last 6 days, or a UC sign of receipt short of a putaway.
    conflicts = sorted({c for i in items for c in conflicting_signals(i)})
    if conflicts:
        return v(CHECK_FIRST, "check: " + "; ".join(conflicts), how)
    notes = sorted({n for i in items for n in courier_notes(i)})
    return v(CLAIM, "refunded; no putaway, stock grade, RTO receipt or reimbursement"
             + (f" ({'; '.join(notes)})" if notes else ""), how)


SAFE_ITEM_STATUS = {"DELIVERED", "DISPATCHED", "SHIPPED", "COMPLETE"}


def _early(status: str | None) -> bool:
    """A return-shipment status that means it never left the customer (or was called off)."""
    return all(("CREATED" in x or "CANCEL" in x) for x in (status or "").upper().split(",") if x)


def conflicting_signals(i: dict) -> list[str]:
    """UC signs that the unit may be back (or about to be), short of a putaway."""
    out = []
    if i.get("return_activity_recent"):
        out.append("return/RTO moved in UC in the last 6 days: wait for the putaway")
    st = (i.get("status") or "").upper()
    if st == "CANCELLED" and i.get("packed"):
        out.append("UC item cancelled after packing (usual after a return putaway)")
    elif st and st != "CANCELLED" and st not in SAFE_ITEM_STATUS:
        out.append(f"UC item status {st}")
    return out


def courier_notes(i: dict) -> list[str]:
    """Courier-side facts kept on the claim for the reviewer; they do not block it."""
    out = []
    if i.get("courier_delivered"):
        out.append("courier scan says delivered, no UC receipt")
    if i.get("rto_exists") or i.get("courier_return_status"):
        out.append(f"RTO {i.get('rto_tracking') or i.get('courier_return_status') or ''}".strip())
    if i.get("cir_tracking") and not _early(i["cir_tracking"]):
        out.append(f"return shipment {i['cir_tracking']}")
    if (i.get("return_status") or "").upper() not in ("", "CREATED"):
        out.append(f"reverse pickup {i['return_status']}")
    return out


@dataclass
class Claim:
    order_id: str
    lines: list[LineVerdict] = field(default_factory=list)
    dropped: list[LineVerdict] = field(default_factory=list)

    @property
    def window(self) -> Window:
        # earliest line decides: waiting for a later sibling would lapse the first one
        return Window(min(anchor_date(l.refund_at) for l in self.lines))

    @property
    def gate(self) -> str:
        return CHECK_FIRST if any(l.gate == CHECK_FIRST for l in self.lines) else CLAIM

    @property
    def reason(self) -> str:
        return "; ".join(sorted({l.reason for l in self.lines if l.gate == self.gate}))

    @property
    def value_inr(self) -> float:
        return round(sum(l.value_inr for l in self.lines), 2)

    @property
    def sub_channel(self) -> str:
        return ",".join(sorted({l.sub_channel for l in self.lines}))


def lines_per_order(rows: list[dict]) -> dict[str, int]:
    n: dict[str, int] = {}
    for r in rows:
        n[r["order_id"]] = n.get(r["order_id"], 0) + 1
    return n


def build_claims(rows: list[dict]) -> tuple[dict[str, Claim], dict[str, list[LineVerdict]]]:
    """(claims by order with at least one CLAIM/CHECK_FIRST line, dropped lines by order).

    An order whose every SAFE-T line is DROP shows up only in the second dict; the store uses it
    to retire claims it was watching."""
    per_order = lines_per_order(rows)
    claims: dict[str, Claim] = {}
    dropped: dict[str, list[LineVerdict]] = {}
    for r in rows:
        lv = gate_line(r, per_order[r["order_id"]])
        if lv.gate in (CLAIM, CHECK_FIRST):
            claims.setdefault(lv.order_id, Claim(lv.order_id)).lines.append(lv)
        elif lv.gate == DROP:
            dropped.setdefault(lv.order_id, []).append(lv)
    for oid, ds in dropped.items():
        if oid in claims:
            claims[oid].dropped.extend(ds)
    return claims, dropped
