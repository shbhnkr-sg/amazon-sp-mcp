"""Live SP-API recheck of one order, right before a claim is queued and again before it is filed.

The warehouse tables can lag; this asks Amazon directly (Finances getFinancialEventsByOrderId)
whether a SAFE-T payout or any reimbursement has landed since, and re-reads the refund debit
timestamp that anchors the window.
"""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime

REIMB_ADJUSTMENTS = {"SERRACReimbursement", "ReturnPostageBilling_Reimbursement"}


@dataclass
class Verify:
    ok: bool
    refund_first_at: datetime | None = None
    safet_claims: list[dict] = field(default_factory=list)  # [{claim_id, amount, posted}]
    reimbursements: list[dict] = field(default_factory=list)
    error: str = ""

    @property
    def already_paid(self) -> bool:
        return bool(self.safet_claims) or bool(self.reimbursements)


def _amt(m) -> float:
    return float((m or {}).get("CurrencyAmount") or 0)


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def parse_events(pages: list[dict]) -> Verify:
    """Verify from the FinancialEvents payloads of one order (all pages)."""
    v = Verify(ok=True)
    refunds = []
    for payload in pages:
        ev = (payload or {}).get("FinancialEvents") or {}
        for r in ev.get("RefundEventList") or []:
            if (d := _dt(r.get("PostedDate"))):
                refunds.append(d)
        for s in ev.get("SAFETReimbursementEventList") or []:
            v.safet_claims.append({"claim_id": s.get("SAFETClaimId"), "amount": _amt(s.get("ReimbursedAmount")),
                                   "posted": s.get("PostedDate"), "reason": s.get("ReasonCode")})
        for a in ev.get("AdjustmentEventList") or []:
            if a.get("AdjustmentType") in REIMB_ADJUSTMENTS and _amt(a.get("AdjustmentAmount")) > 0:
                v.reimbursements.append({"type": a.get("AdjustmentType"), "amount": _amt(a.get("AdjustmentAmount")),
                                         "posted": a.get("PostedDate")})
    v.refund_first_at = min(refunds) if refunds else None
    return v


def _client():  # pragma: no cover - thin wrapper over the SDK
    from sp_api.api import FinancesV0
    from sp_api.base import Marketplaces

    mid = os.getenv("MARKETPLACE_ID", "A21TJRUUN4KGV")
    mkt = next(m for m in Marketplaces if m.marketplace_id == mid)
    return FinancesV0(credentials=dict(refresh_token=os.environ["LWA_REFRESH_TOKEN"],
                                       lwa_app_id=os.environ["LWA_CLIENT_ID"],
                                       lwa_client_secret=os.environ["LWA_CLIENT_SECRET"]),
                      marketplace=mkt)


def verify_order(order_id: str, client=None, attempts: int = 5) -> Verify:
    """Never raises: an API failure returns ok=False so the caller holds the claim for a retry."""
    from sp_api.base.exceptions import SellingApiException

    client = client or _client()
    pages, token = [], None
    try:
        for _ in range(10):
            kw = {"NextToken": token} if token else {"MaxResultsPerPage": 100}
            for i in range(attempts):
                try:
                    payload = client.get_financial_events_for_order(order_id, **kw).payload
                    break
                except SellingApiException as e:
                    if getattr(e, "code", None) not in (429, 500, 502, 503, 504) or i == attempts - 1:
                        raise
                    time.sleep(2 ** i + random.random())
            pages.append(payload)
            token = (payload or {}).get("NextToken")
            if not token:
                break
    except Exception as e:  # noqa: BLE001 - reported, claim held
        return Verify(ok=False, error=f"{type(e).__name__}: {e}"[:300])
    return parse_events(pages)
