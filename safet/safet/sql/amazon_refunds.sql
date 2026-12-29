-- Airbyte (Amazon SP extras -> finance_transactions, Finances API 2024-06-19), read-only.
-- One row per order item that had a Refund posted since the lookback start, with the order's shipment
-- principal (for the half-refunded rule), any other reimbursements on the order, and SAFE-T payouts
-- (Adjustment / SERRACReimbursement), which carry the order id.
-- The stream is append_dedup on transactionId; the distinct on keeps the newest copy anyway.
with ft as (
  select distinct on (t."transactionId")
         t."transactionId" as tid, t."transactionType" as ttype, t."transactionStatus" as tstatus,
         t.description, t."postedDate"::timestamptz as posted, t."relatedIdentifiers" as rids,
         t.items, t."totalAmount" as total
  from amazon_selling_partner.finance_transactions t
  where t."transactionType" in ('Refund', 'Shipment', 'Adjustment', 'FBAInventoryReimbursement')
    and t."transactionStatus" in ('RELEASED', 'DEFERRED')
  order by t."transactionId", t._airbyte_extracted_at desc
),
fto as (
  select ft.*,
         (select r->>'relatedIdentifierValue' from jsonb_array_elements(ft.rids) r
           where r->>'relatedIdentifierName' = 'ORDER_ID' limit 1) as order_id
  from ft
),
orders_in as (
  select distinct order_id from fto
  where ttype = 'Refund' and posted >= %(since)s and order_id is not null
),
it as (
  select f.order_id, f.ttype, f.posted, i.item,
         (select x->>'itemRelatedIdentifierValue' from jsonb_array_elements(i.item->'relatedIdentifiers') x
           where x->>'itemRelatedIdentifierName' = 'ORDER_ADJUSTMENT_ITEM_ID' limit 1) as order_item_id,
         (select c->>'sku' from jsonb_array_elements(i.item->'contexts') c
           where c->>'contextType' = 'ProductContext' limit 1) as sku,
         (select c->>'fulfillmentNetwork' from jsonb_array_elements(i.item->'contexts') c
           where c->>'contextType' = 'ProductContext' limit 1) as fulfillment_network,
         ((i.item->'totalAmount'->>'currencyAmount'))::numeric as itot,
         (select coalesce(sum((b->>'currencyAmount')::numeric), 0)
            from jsonb_path_query(i.item, 'strict $.**?(@.breakdownType == "OurPricePrincipal").breakdownAmount') b) as principal,
         (select coalesce(sum((b->>'currencyAmount')::numeric), 0)
            from jsonb_path_query(i.item, 'strict $.**?(@.breakdownType == "OurPriceTax").breakdownAmount') b) as tax
  from fto f
  join orders_in o on o.order_id = f.order_id
  cross join lateral jsonb_array_elements(coalesce(f.items, '[]'::jsonb)) as i(item)
  where f.ttype in ('Refund', 'Shipment')
),
line as (
  select order_id, order_item_id,
         min(sku) as sku,
         min(fulfillment_network) as fulfillment_network,
         min(posted) filter (where ttype = 'Refund') as first_refund_at,
         max(posted) filter (where ttype = 'Refund') as last_refund_at,
         coalesce(sum(principal) filter (where ttype = 'Refund'), 0) as refund_principal,
         coalesce(sum(tax) filter (where ttype = 'Refund'), 0) as refund_tax,
         coalesce(sum(itot) filter (where ttype = 'Refund'), 0) as refund_total,
         coalesce(sum(principal) filter (where ttype = 'Shipment'), 0) as order_principal
  from it
  group by 1, 2
),
reimb as (
  select f.order_id,
         json_agg(json_build_object(
           'sku', (select c->>'sku' from jsonb_array_elements(f.items->0->'contexts') c
                    where c->>'contextType' = 'ProductContext' limit 1),
           'reason', f.description, 'amount', (f.total->>'currencyAmount')::numeric,
           'id', f.tid)) as reimbursements
  from fto f
  join orders_in o on o.order_id = f.order_id
  where f.ttype = 'FBAInventoryReimbursement'
  group by 1
),
serrac as (
  select f.order_id, sum((f.total->>'currencyAmount')::numeric) as safet_paid, min(f.posted) as safet_paid_at
  from fto f
  join orders_in o on o.order_id = f.order_id
  where f.ttype = 'Adjustment' and f.description = 'SERRACReimbursement'
  group by 1
)
select line.order_id, line.order_item_id, line.sku, line.fulfillment_network,
       line.first_refund_at, line.last_refund_at,
       line.refund_principal, line.refund_tax, line.refund_total, line.order_principal,
       reimb.reimbursements, serrac.safet_paid, serrac.safet_paid_at
from line
left join reimb on reimb.order_id = line.order_id
left join serrac on serrac.order_id = line.order_id
-- every line of the order is returned, refunded or not: the rules need the order's line count to
-- avoid matching a refunded FBA line to a sibling Flex line's Unicommerce item
order by line.order_id, line.order_item_id
