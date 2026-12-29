# safet: Amazon.in SAFE-T claim harness

This harness files SAFE-T "refunded, return not received" claims for Seller Flex, Easy Ship and self-ship orders. Each claim goes in on day 70 after the refund debit (the window is days 50 to 75). It runs next to the read-only MCP server in this repo but as its own container, because filing is a write. The reasoning, including an adversarial review, is in [DESIGN.md](DESIGN.md).

## How filing works

SP-API has **no operation for filing a SAFE-T claim**. A claim can only be filed in Seller Central, under Orders > Manage SAFE-T claims. The harness files it with the same HTTP calls that page makes, sent with plain `httpx` and the Seller Central cookies. A browser is started only to sign in. Everything before the submit uses data:

| Step | Source |
|---|---|
| Refund debit time and amount, reimbursements, SAFE-T payouts (`SERRACReimbursement`) | Airbyte `amazon_selling_partner.finance_transactions` (Finances API 2024-06-19) |
| Flex / Easy Ship / self-ship, return or RTO received, reverse pickup open | Fivetran `unicommerce.*` (source of truth for our warehouse) |
| Live recheck before queueing and before filing; payout after filing | SP-API `getFinancialEventsByOrderId` (LWA credentials from `../.env`) |
| Sign-in | Headless Chromium on vm144, only to sign in and save cookies (`safet login`) |
| Filing | Plain HTTP calls to Seller Central with those cookies, steps in `safet/http_flow.json` |
| Egress | Every Seller Central request, sign-in included, goes through the tinyproxy on dockerhost (`SC_PROXY`) |

The empty Airbyte report streams (returns, reimbursements, fulfilled shipments) are not used.

## Life of a claim

```
WATCHING ──day 70──▶ DUE ──SP-API recheck──▶ PENDING_APPROVAL ──person──▶ APPROVED ──▶ FILING ──▶ FILED ──payout──▶ PAID
                       │                                                                                   │
                       └─ return / reimbursement arrives ─▶ DROPPED        INELIGIBLE · NEEDS_HUMAN · LAPSED (after day 73)
```

- One claim per order, because Amazon allows one SAFE-T claim per order ID.
- Gates, applied per line: at least 50% refunded; no Unicommerce putaway, stock grade or RTO receipt; no reimbursement or SAFE-T payout on the order. Courier scans don't count once the return has been still for 6 days, because UC marks a real arrival within 5–6 days. Recent return activity, a partial receipt, an item cancelled after packing or an unmatched Easy Ship line makes the claim CHECK_FIRST. Every claim, CHECK_FIRST or not, needs a person's approval before the filer submits it.
- Before approval, the harness asks Amazon's SAFE-T eligibility check (read-only) about each due claim. Amazon's `RETURN_DELIVERED_REFUND_ISSUED` (an OTP-confirmed handover to our warehouse) closes the claim with a WAREHOUSE_CHECK flag and it is never filed. An existing claim is recorded, and an out-of-window one is closed. The rest reach the approval page with Amazon's answer.
- Day 0 is the earlier of the IST and UTC dates of the first refund debit. The claim is filed on day 70, retried through day 73, and marked LAPSED after that.
- Guards stop all filing for the run when the source data is more than 36 h old, outside 09:00–19:00 IST, when the 90-day claims to SAFE-T refunds ratio is above 6% (Amazon flags above 8%), or when `FILER_MODE=off`.
- Every transition is a row in `events`, with actor (detect, spapi, policy, filer, web:IP or cli) and reason. Every filing attempt keeps each request and response (cookies and anti-CSRF tokens masked) under `safet-data/audit/<order>/<time>-<mode>/`.
- Before filing, the filer searches the Manage SAFE-T claims list for the order and stops if a claim already exists. FILING is committed before the submit request is sent. If a run crashes, times out or gets an unclear answer after that, the claim goes to NEEDS_HUMAN and is never re-submitted on its own.

## Deploy (vm144)

The harness runs on vm144. It reads the warehouse on dockerhost over tailscale (`100.112.109.66:5431`, the same route Airbyte on vm144 uses) and sends every Seller Central request through the tinyproxy on dockerhost, so Amazon always sees the same egress IP.

```bash
ssh vm144
git clone https://github.com/shbhnkr-sg/amazon-sp-mcp && cd amazon-sp-mcp   # ../.env holds the LWA_* keys
cd safet
cp safet.env.example safet.env        # DSN password, APPROVAL_TOKEN, SC_PROXY
# ~/.config/safet/sc.json: amazon_email / amazon_password / amazon_totp_secret, chmod 600
chmod 600 safet.env
mkdir -p safet-data && sudo chown 1000 safet-data
docker compose up -d --build
docker compose exec safet xvfb-run -a safet login   # sign-in through the proxy, saves cookies
docker compose exec safet xvfb-run -a safet capture <order>   # record the SAFE-T calls
docker compose exec safet safet cycle   # first run by hand
```

The approval page is at `http://vm144:3110/?t=<APPROVAL_TOKEN>`. It lists each claim with its gate, its last filing day and its audit trail (the requests sent and the answers), with Approve / Don't file buttons.

### Seller Central session

`safet login` starts Chromium on a virtual display inside the container (xvfb), goes through `SC_PROXY`, and signs in the same way the amazon-auto-review bot on findtrades does: email, password, then a TOTP code, then the India account picker. It saves the cookies to `safet-data/seller-central-session.json` (mode 600), and the filer reuses them for plain HTTP calls. When Amazon sends the sign-in page mid-run, the filer signs in again once (only before a submit) and carries on. If that fails, the digest asks for `safet login`. The harness never solves a captcha: a captcha stops the run as NEEDS_HUMAN.

Credentials come from a JSON file with amazon-auto-review's key names (`amazon_email`, `amazon_password`, `amazon_totp_secret`), at `~/.config/safet/sc.json` on vm144 (chmod 600, owned by uid 1000), which compose mounts read-only as `SC_SECRETS_FILE`. `SC_EMAIL` / `SC_PASSWORD` / `SC_TOTP_SECRET` override it. Without either, sign in in any browser, export the amazon.in cookies (Cookie-Editor JSON or cookies.txt) and run `safet import-cookies <file>`. `safet session` shows when and how the cookies were saved, without printing them.

`SC_PROXY` is required (`http://100.112.109.66:8888`, the `spf-proxy` tinyproxy on dockerhost, which accepts only vm144). With no value, filing and sign-in refuse to start, so nothing ever leaves from vm144's own Oracle IP. `SC_PROXY=direct` turns the proxy off, which is meant for tests only.

### Calibrating the HTTP calls

`safet capture [ORDER]` opens Manage SAFE-T claims with the saved cookies, records every call the page makes, opens the new-claim form and, given an order, types it and presses only "Check eligibility". It never presses Continue or Submit. It also lists the API paths found in the page's scripts. The output goes to `safet-data/audit/capture/<time>/` with cookies and tokens masked, and it is what `http_flow.json` is written from. The submit call itself is read from the page's scripts, or from one claim filed by hand.

### Rollout

1. `FILER_MODE=dry_run` (default). Approve a few claims. The filer sends the read-only calls (claim search, eligibility) and writes the submit request it would send to the audit folder without sending it. Check them with `safet calibrate <order>`.
2. A claim is two calls: `POST /safet-claims/disputemanagement/eligibility` (read-only; also used by dry runs) and `POST /safet-claims/disputemanagement/submit`. Eligibility returns Amazon's own code for each line, and the subreason comes from the table in `http_flow.json`: `LOST_IN_TRANSIT` → RNOTR-a "Item was refunded but not returned to me". `RETURN_DELIVERED_REFUND_ISSUED` (Amazon has a delivery scan) is held for a person, and so is any code with no rule. `CLAIM_ALREADY_EXISTS` records the existing claim ID and never files.
3. `FILER_MODE=live`. Approval stays manual, and a claim waiting on its last day is marked URGENT in the digest.

## Commands

```
safet cycle | worker | detect | queue | file | outcomes | digest
safet status [--all]            safet show ORDER
safet approve ORDER... | --all-clean      safet reject ORDER --reason ...
safet approve-early ORDER... --actor NAME [--reason ...]   file from day 50 (not 70) once Amazon says eligible
safet mark-filed ORDER --claim-id X --on YYYY-MM-DD --reason "filed by hand"   # never refile it
safet calibrate ORDER           # dry run for one order: read-only calls, submit written not sent
safet login | import-cookies FILE | session    # Seller Central cookies
safet parity claims_due_YYYY-MM-DD.csv   # compare with fin-engine claims_due.py
```

## Tests

```bash
uv sync
SAFET_TEST_PG=postgresql://postgres@localhost:5432/postgres uv run pytest -q
```

The SQL tests build a throwaway database shaped like the Airbyte and Fivetran tables. The filer tests run the HTTP flow against a fake SAFE-T API and check that it never sends the submit in dry-run, reads the claim ID in live mode, refuses when the claim state moved, skips orders already filed, handles ineligible orders, never retries an unclear submit, signs in again once on an expired session, refuses to run without a proxy or with an uncalibrated flow, and masks cookies and tokens in the audit.
