-- Fivetran Unicommerce: the order's UC items with receipt flags (logic from reco/amazon/recon/sql/uc_amazon_lines.sql).
with so as (
  select s.code, s.display_order_code as order_id, s.channel
  from unicommerce.sale_order s
    where s.display_order_code = any(%(order_ids)s)
    and s.channel in ('AMAZON_IN', 'AMAZON_FLEX', 'AMAZON_FLEX_API', 'AMAZON_EASYSHIP')
    and not coalesce(s._fivetran_deleted, false)
),
rto as (
  select x.sale_order_code, x.sale_order_item_code, bool_or(coalesce(x.inventory_type, '') <> '') as received,
         bool_or(x.tracking_status = 'RTO_DELIVERED_TO_SELLER') as courier_delivered,
         string_agg(distinct x.tracking_status, ',') as tracking,
         max(x._fivetran_synced) as synced
  from unicommerce.rto_sale_order_item x
  join so on so.code = x.sale_order_code
  where not coalesce(x._fivetran_deleted, false)
  group by 1, 2
),
cir as (
  select c.sale_order_code, c.sale_order_item_code,
         bool_or(coalesce(c.inventory_type, '') <> '') as received,
         bool_or(c.tracking_status = 'CIR_DELIVERED_TO_SELLER') as courier_delivered,
         string_agg(distinct c.tracking_status, ',') as tracking,
         max(c._fivetran_synced) as synced
  from unicommerce.cir_sale_order_item c
  join so on so.code = c.sale_order_code
  where not coalesce(c._fivetran_deleted, false)
  group by 1, 2
),
uci as (
  select so.order_id,
         json_agg(json_build_object(
           'channel', so.channel,
           'item_code', i.channel_sale_order_item_code,
           'sku', upper(coalesce(nullif(i.bundle_sku_code, ''), i.item_sku)),
           'status', i.status_code,
           'packed', coalesce(i.shipping_package_code, '') <> '',
           -- a putaway code on the return counts as received even if the status was never moved;
           -- so does an inventory type (GOOD/BAD_INVENTORY) on the customer-return item
           'return_received', coalesce(sr.status_code = 'COMPLETE' or coalesce(sr.putaway_code, '') <> '', false)
                              or coalesce(c.received, false),
           'return_open', coalesce(i.reverse_pickup_code, '') <> '',
           'rto_received', coalesce(r.received, false) or pr.code is not null,
           -- courier says it reached us but nothing was put away: a person must look in the warehouse
           'courier_delivered', coalesce(c.courier_delivered, false) or coalesce(r.courier_delivered, false),
           'return_status', sr.status_code,
           'cir_tracking', c.tracking,
           'rto_exists', r.sale_order_code is not null,
           'rto_tracking', r.tracking,
           'courier_return_status', pr2.status_code,
           -- Fivetran re-syncs a UC row only when UC changes it, so this is when the return or RTO
           -- last moved. Rid: a return that arrives is marked in UC within 5-6 days.
           'return_activity_recent', greatest(c.synced, r.synced, sr._fivetran_synced, pr2._fivetran_synced)
                                     > now() - interval '6 days'
         ) order by i.code) as uc_items
  from so
  join unicommerce.sale_order_item i
    on i.sale_order_code = so.code and not coalesce(i._fivetran_deleted, false)
  left join unicommerce.sale_order_return sr
    on sr.code = i.reverse_pickup_code and sr.sale_order_code = so.code
   and not coalesce(sr._fivetran_deleted, false)
  left join rto r on r.sale_order_code = so.code and r.sale_order_item_code = i.code
  left join cir c on c.sale_order_code = so.code and c.sale_order_item_code = i.code
  left join unicommerce.sale_order_return pr2
    on pr2.code = i.shipping_package_code and pr2.sale_order_code = so.code
   and pr2.type = 'Courier Returned' and not coalesce(pr2._fivetran_deleted, false)
  left join unicommerce.sale_order_return pr
    on pr.code = i.shipping_package_code and pr.sale_order_code = so.code
   and pr.type = 'Courier Returned' and coalesce(pr.putaway_code, '') <> ''
   and not coalesce(pr._fivetran_deleted, false)
  group by 1
)
select order_id, uc_items from uci
