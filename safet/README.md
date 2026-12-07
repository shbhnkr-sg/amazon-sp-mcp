# safet: Amazon.in SAFE-T claim harness

This harness files SAFE-T "refunded, return not received" claims for Seller Flex, Easy Ship and self-ship orders. Each claim goes in on day 70 after the refund debit (the window is days 50 to 75). It runs next to the read-only MCP server in this repo but as its own container, because filing is a write. The reasoning, including an adversarial review, is in [DESIGN.md](DESIGN.md).

## Why a browser step

SP-API has **no operation for filing a SAFE-T claim**. A claim can only be filed in Seller Central, under Orders > Manage SAFE-T claims. Everything except the final submit uses data:

| Step | Source |
|---|---|
| Refund debit time and amount, reimbursements, SAFE-T payouts (`SERRACReimbursement`) | Airbyte `amazon_selling_partner.finance_transactions` (Finances API 2024-06-19) |
| Flex / Easy Ship / self-ship, return or RTO received, reverse pickup open | Fivetran `unicommerce.*` (source of truth for our warehouse) |
| Live recheck before queueing and before filing; payout after filing | SP-API `getFinancialEventsByOrderId` (LWA credentials from `../.env`) |
| Filing | Playwright on Seller Central, steps in `safet/flow.json` |

The empty Airbyte report streams (returns, reimbursements, fulfilled shipments) are not used.

## Life of a claim

```
WATCHING ──day 70──▶ DUE ──SP-API recheck──▶ PENDING_APPROVAL ──person──▶ APPROVED ──▶ FILING ──▶ FILED ──payout──▶ PAID
                       │                                                                                   │
                       └─ return / reimbursement arrives ─▶ DROPPED        INELIGIBLE · NEEDS_HUMAN · LAPSED (after day 73)
```

- One claim per order, because Amazon allows one SAFE-T claim per order ID.
- Gates, applied per line: at least 50% refunded; no Unicommerce putaway, stock grade or RTO receipt; no reimbursement or SAFE-T payout on the order. Courier scans don't count once the return has been still for 6 days, because UC marks a real arrival within 5–6 days. Recent return activity, a partial receipt, an item cancelled after packing or an unmatched Easy Ship line makes the claim CHECK_FIRST. Every claim, CHECK_FIRST or not, needs a person's approval before the filer submits it.
- Day 0 is the earlier of the IST and UTC dates of the first refund debit. The claim is filed on day 70, retried through day 73, and marked LAPSED after that.
- Guards stop all filing for the run when the source data is more than 36 h old, outside 09:00–19:00 IST, when the 90-day claims to SAFE-T refunds ratio is above 6% (Amazon flags above 8%), or when `FILER_MODE=off`.
- Every transition is a row in `events`, with actor (detect, spapi, policy, filer, web:IP or cli) and reason. Every filing attempt keeps a screenshot and the HTML of each step under `safet-data/audit/<order>/<time>-<mode>/`.
- Before filing, the filer searches the Manage SAFE-T claims list for the order and stops if a claim already exists. If a run crashes after the submit click, the claim goes to NEEDS_HUMAN and is never re-submitted on its own.

## Deploy (dockerhost)

```bash
cd amazon-sp-mcp/safet
cp safet.env.example safet.env        # fill in the DSN password and APPROVAL_TOKEN
mkdir -p safet-data && sudo chown 1000 safet-data
docker compose up -d --build
docker compose exec safet safet cycle   # first run by hand
```

The approval page is at `http://dockerhost:3110/?t=<APPROVAL_TOKEN>`. It lists each claim with its gate, its last filing day, its audit trail and screenshots, and Approve / Don't file buttons.

### Seller Central session (one time, then whenever the digest says so)

On the Mac: `cd safet && uv sync && uv run playwright install chromium && SAFET_DATA=./safet-data uv run safet login`. Sign in in the window that opens. Then copy `safet-data/seller-central-state.json` to `safet/safet-data/` on dockerhost. For unattended re-login, set `SC_EMAIL`, `SC_PASSWORD` and `SC_TOTP_SECRET` in `safet.env` (the TOTP secret is the authenticator-app key). The filer never solves a captcha.

### Rollout

1. `FILER_MODE=dry_run` (default). Approve a few claims. The filer walks the real form, stops before Submit and saves screenshots. Check them with `safet calibrate <order>` and adjust `flow.json` if a locator misses.
2. `FILER_MODE=live`. Approval stays manual, and a claim waiting on its last day is marked URGENT in the digest.

## Commands

```
safet cycle | worker | detect | queue | file | outcomes | digest
safet status [--all]            safet show ORDER
safet approve ORDER... | --all-clean      safet reject ORDER --reason ...
safet mark-filed ORDER --claim-id X --on YYYY-MM-DD --reason "filed by hand"   # never refile it
safet calibrate ORDER           # dry-run walk of the live form for one order
safet parity claims_due_YYYY-MM-DD.csv   # compare with fin-engine claims_due.py
```

## Tests

```bash
uv sync && uv run playwright install chromium
SAFET_TEST_PG=postgresql://postgres@localhost:5432/postgres uv run pytest -q
```

The SQL tests build a throwaway database shaped like the Airbyte and Fivetran tables. The filer tests drive a fake SAFE-T page and check that it never submits in dry-run, reads the claim ID in live mode, refuses when the claim state moved, skips orders already in the list, handles ineligible orders and stops at a sign-in page.
