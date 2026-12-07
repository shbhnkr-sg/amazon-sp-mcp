"""Load candidate rows: Amazon refunds from the Airbyte tables, Unicommerce receipts from the
Fivetran tables. Both live in the dockerhost `fivetran` database; the DSNs are separate settings so
either source can move without code changes. Every session is read-only."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Settings
from .cycle import Detection

SQL = Path(__file__).with_name("sql")

FRESHNESS = {
    "amazon": [("amazon_selling_partner.finance_transactions", "_airbyte_extracted_at")],
    "uc": [("unicommerce.sale_order", "_fivetran_synced"), ("unicommerce.sale_order_item", "_fivetran_synced"),
           ("unicommerce.sale_order_return", "_fivetran_synced"),
           ("unicommerce.rto_sale_order_item", "_fivetran_synced")],
}


def _connect(dsn: str):
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(dsn, row_factory=dict_row, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=600s")


def stale_tables(conn, tables, max_age_h: float, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    out = []
    for table, col in tables:
        ts = conn.execute(f"select max({col}) as ts from {table}").fetchone()["ts"]
        if ts is None:
            out.append(f"{table}: never synced")
        else:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = (now - ts).total_seconds() / 3600
            if age > max_age_h:
                out.append(f"{table}: {age:.0f} h old")
    return out


def _json(v):
    if v is None or isinstance(v, (list, dict)):
        return v or []
    return json.loads(v)


def merge(amazon_rows: list[dict], uc_by_order: dict[str, list]) -> list[dict]:
    rows = []
    for r in amazon_rows:
        r = dict(r)
        for k in ("refund_principal", "refund_tax", "refund_total", "order_principal", "safet_paid"):
            if r.get(k) is not None:
                r[k] = float(r[k])
        r["reimbursements"] = _json(r.get("reimbursements"))
        r["uc_items"] = _json(uc_by_order.get(r["order_id"]))
        rows.append(r)
    return rows


def load(s: Settings, now: datetime | None = None) -> Detection:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=s.lookback_days)
    with _connect(s.amazon_dsn) as az:
        stale = stale_tables(az, FRESHNESS["amazon"], s.max_source_age_h, now)
        amazon_rows = az.execute((SQL / "amazon_refunds.sql").read_text(), {"since": since}).fetchall()
    order_ids = sorted({r["order_id"] for r in amazon_rows})
    with _connect(s.uc_dsn) as uc:
        stale += stale_tables(uc, FRESHNESS["uc"], s.max_source_age_h, now)
        uc_rows = uc.execute((SQL / "uc_items.sql").read_text(), {"order_ids": order_ids}).fetchall() if order_ids else []
    return Detection(merge(amazon_rows, {r["order_id"]: r["uc_items"] for r in uc_rows}), stale)
