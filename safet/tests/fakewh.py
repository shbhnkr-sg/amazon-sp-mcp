"""A fake warehouse: the Airbyte finance_transactions table and the Fivetran Unicommerce tables,
with just the columns the harness reads, filled with SP-API-shaped rows."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

DDL = """
drop schema if exists amazon_selling_partner cascade;
drop schema if exists unicommerce cascade;
create schema amazon_selling_partner;
create schema unicommerce;
create table amazon_selling_partner.finance_transactions (
  _airbyte_raw_id text, _airbyte_extracted_at timestamptz, "transactionId" text, "transactionType" text,
  "transactionStatus" text, description text, "postedDate" varchar, "relatedIdentifiers" jsonb, items jsonb,
  "totalAmount" jsonb, contexts jsonb, breakdowns jsonb);
create table unicommerce.sale_order (code text, display_order_code text, channel text, created bigint,
  _fivetran_deleted boolean, _fivetran_synced timestamptz);
create table unicommerce.sale_order_item (code text, sale_order_code text, channel_sale_order_item_code text,
  status_code text, bundle_sku_code text, item_sku text, reverse_pickup_code text, shipping_package_code text,
  _fivetran_deleted boolean, _fivetran_synced timestamptz);
create table unicommerce.sale_order_return (code text, sale_order_code text, status_code text, putaway_code text,
  type text, _fivetran_deleted boolean, _fivetran_synced timestamptz);
create table unicommerce.rto_sale_order_item (sale_order_code text, sale_order_item_code text, inventory_type text,
  tracking_status text, _fivetran_deleted boolean, _fivetran_synced timestamptz);
create table unicommerce.cir_sale_order_item (sale_order_code text, sale_order_item_code text, inventory_type text,
  tracking_status text, putaway_qc_comment text, _fivetran_deleted boolean, _fivetran_synced timestamptz);
"""


def money(x: float) -> dict:
    return {"currencyCode": "INR", "currencyAmount": x}


def item(order_item_id: str, sku: str, network: str, principal: float, tax: float, extra: float = 0) -> dict:
    return {
        "description": f"dress ({sku})",
        "totalAmount": money(round(principal + tax + extra, 2)),
        "contexts": [{"contextType": "ProductContext", "sku": sku, "quantityShipped": 1,
                      "fulfillmentNetwork": network}],
        "relatedIdentifiers": [{"itemRelatedIdentifierName": "ORDER_ADJUSTMENT_ITEM_ID",
                                "itemRelatedIdentifierValue": order_item_id}],
        "breakdowns": [
            {"breakdownType": "ProductCharges", "breakdownAmount": money(principal), "breakdowns": [
                {"breakdownType": "OurPricePrincipal", "breakdownAmount": money(principal)}]},
            {"breakdownType": "Tax", "breakdownAmount": money(tax), "breakdowns": [
                {"breakdownType": "OurPriceTax", "breakdownAmount": money(tax)}]},
            {"breakdownType": "AmazonFees", "breakdownAmount": money(extra), "breakdowns": [
                {"breakdownType": "RefundCommission", "breakdownAmount": money(extra)}]},
        ],
    }


class Wh:
    def __init__(self, conn, now: datetime):
        self.c, self.now, self.n = conn, now, 0
        conn.execute(DDL)

    def txn(self, ttype: str, order_id: str, posted: datetime, items: list[dict], total: float,
            description: str | None = None, status: str = "RELEASED", copies: int = 1):
        self.n += 1
        for k in range(copies):  # append-mode duplicates share the transactionId
            self.c.execute(
                'insert into amazon_selling_partner.finance_transactions values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (f"raw{self.n}-{k}", self.now - timedelta(hours=1 + k), f"T{self.n}", ttype, status,
                 description or ttype, posted.isoformat().replace("+00:00", "Z"),
                 json.dumps([{"relatedIdentifierName": "ORDER_ID", "relatedIdentifierValue": order_id}]),
                 json.dumps(items), json.dumps(money(total)), "[]", "[]"))

    def sale(self, order_id, oiid, sku, network, price=900.0, tax=45.0, at=None):
        self.txn("Shipment", order_id, at or self.now - timedelta(days=100), [item(oiid, sku, network, price, tax)],
                 price + tax, "Order Payment")

    def refund(self, order_id, oiid, sku, network, at, price=900.0, tax=45.0, copies=1):
        self.txn("Refund", order_id, at, [item(oiid, sku, network, -price, -tax, -60)], -(price + tax + 60),
                 "Refund", copies=copies)

    def uc(self, order_id, channel, items: list[dict]):
        code = "SO" + order_id
        self.c.execute("insert into unicommerce.sale_order values (%s,%s,%s,%s,false,%s)",
                       (code, order_id, channel, 0, self.now - timedelta(hours=2)))
        for i, it in enumerate(items):
            ic = f"{code}-{i}"
            moved = self.now - timedelta(days=it.get("moved_days_ago", 30))  # when the return last changed
            rp = f"RP{ic}" if it.get("return_open") or it.get("return_received") else None
            self.c.execute("insert into unicommerce.sale_order_item values (%s,%s,%s,%s,%s,%s,%s,%s,false,%s)",
                           (ic, code, it.get("item_code", ""), it.get("status", "DELIVERED"), None, it["sku"], rp,
                            f"SP{ic}", self.now - timedelta(hours=2)))
            if it.get("return_received"):
                self.c.execute("insert into unicommerce.sale_order_return values (%s,%s,'COMPLETE','PA1','Customer Returned',false,%s)",
                               (rp, code, moved))
            if it.get("rto_received") or it.get("rto_courier"):
                self.c.execute("insert into unicommerce.rto_sale_order_item values (%s,%s,%s,%s,false,%s)",
                               (code, ic, "GOOD_INVENTORY" if it.get("rto_received") else None,
                                "RTO_DELIVERED_TO_SELLER", moved))
            if it.get("cir_inventory") or it.get("cir_courier"):
                self.c.execute("insert into unicommerce.cir_sale_order_item values (%s,%s,%s,%s,null,false,%s)",
                               (code, ic, it.get("cir_inventory"),
                                "CIR_DELIVERED_TO_SELLER" if it.get("cir_courier") else "CUSTOMER_RETURN-CREATED",
                                moved))
        # freshness rows exist for every table
        self.c.execute("insert into unicommerce.sale_order_return values ('x','x','x',null,'x',true,%s)",
                       (self.now - timedelta(hours=2),))
        self.c.execute("insert into unicommerce.rto_sale_order_item values ('x','x',null,null,true,%s)",
                       (self.now - timedelta(hours=2),))
