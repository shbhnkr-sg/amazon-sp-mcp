# SAFE-T claim harness: design record (2026-12-07)

Goal: every Amazon.in Seller Flex / Easy Ship / self-ship line that Amazon refunded and whose
return never came back gets a SAFE-T "return not received" claim filed on day 70 after the
refund debit, with nobody having to remember it. Today 1,215 such claims have lapsed and 27 are
open (fin-engine `claims_due.py`, 2026-12-07).

## What SP-API can and cannot do (checked 2026-12-07)

| Need | SP-API | Notes |
|---|---|---|
| Refund debit timestamp per order item | Yes | Finances v2024 `transaction` (type `Refund`, `posted_date`), already synced hourly into the dockerhost `fivetran` DB; `getFinancialEventsByOrderId` for a live recheck |
| Fulfilment (Flex vs FBA vs MFN) | Partly | `fulfillment_network` AFN/MFN on the item; Flex is AFN, so Flex needs the fulfilled-shipments FC (`XEHF`) or the Unicommerce channel |
| Did the return reach our warehouse? | **No** | Flex/Easy Ship returns land in our own warehouse; only Unicommerce knows (`sale_order_return`, `rto_sale_order_item`) |
| Was the line already reimbursed? | Yes | `reimbursements_report`; SAFE-T payouts are `Adjustment / SERRACReimbursement` transactions carrying the order id |
| Existing SAFE-T claim id / state | Partly | `GET_FLAT_FILE_RETURNS_DATA_BY_RETURN_DATE` has SafeT claim id/state/amount, but only for seller-fulfilled returns with an Amazon RMA; Seller Central's own "Download SAFE-T report" covers all claims |
| **File a SAFE-T claim** | **No** | No SP-API operation exists (none in the models repo or release notes through 2026; sellers on the SP-API GitHub confirm the gap for A-to-z/SAFE-T). Filing is Seller Central only: Orders > Manage SAFE-T claims > File a new claim |

So the harness is SP-API data for detection and verification, Unicommerce for the receipt, and a
browser step for filing.

## Proposal (v1)

1. A `safet` service in this repo next to the MCP server: same LWA credentials, separate
   container, so the MCP server keeps its read-only promise.
2. Detection reads the Fivetran tables directly on the dockerhost, read-only. One SQL pulls
   refunded items of the last 120 days with refund timestamp, refunded principal and tax,
   fulfilment network and FC, Unicommerce items for the order, reimbursements and SERRAC payouts.
   Python applies the gates, so the rules are unit tested.
3. Schedule = refund date (IST) + 70 days, the ruling in fin-engine `claims_review/return_lag.md`.
4. Before a claim is queued and again just before it is filed, a live SP-API call
   (`getFinancialEventsByOrderId`) rechecks the refund anchor and any SAFE-T or other reimbursement.
5. A SQLite state file with a claim state machine and an append-only event log (who, when, what).
6. Filing via Playwright in the container, a persistent Seller Central profile, every step
   screenshotted.
7. Rid approves each day's batch on a small web page; nothing files without approval.

## Adversarial review

| # | Attack | Verdict | Change |
|---|---|---|---|
| A1 | "Manual approval of every batch is exactly why 1,215 claims lapsed. A queue nobody opens is the same failure with more code." | Accepted | Approval is a policy, not a gate per claim. `APPROVAL_MODE=auto` auto-approves clean claims under `AUTO_APPROVE_MAX_INR`; only CHECK_FIRST, high-value or odd claims wait for a human. A claim still waiting on day 72 is escalated in the digest. Ship in `manual` + `dry_run` for the first runs, then switch. |
| A2 | "Fivetran can be stale. A return received yesterday but synced tomorrow gets claimed." | Accepted | Freshness gate: if any source table's newest `_fivetran_synced` is older than `MAX_SOURCE_AGE_H` (36 h), nothing is promoted or filed that run. The day-70 hold plus 3 retry days means a stale day only delays. |
| A3 | "Rewriting the recon's claim gates will drift from the tested recon." | Partly | The harness covers one claim type only (SAFE-T return-not-received), with the recon's gates for it: ≥50% refunded, no UC return or RTO receipt, no reimbursement, UC return open = check first. A parity command compares its open list with `claims_due_<date>.csv`, and every difference is listed. FBA "return not received" stays with the recon; it is a different Seller Central flow. |
| A4 | "Amazon counts the window from the debit timestamp in its own zone; a day-73 filing was denied." | Accepted | Anchor = earliest refund `posted_date`, taken in IST *and* UTC; the earlier date wins. File day 70, retry through day 73, then LAPSED with an alert. |
| A5 | "Only one SAFE-T claim per order ID. Two unreceived lines on one order filed as two claims = second one fails or looks like abuse." | Accepted | A claim is per order, holding its lines. If an order already has a filed claim and a new line becomes due, it goes to NEEDS_HUMAN (Amazon wants a reply to the SAFE-T email). |
| A6 | "Amazon's misuse policy flags a claims-to-returns-and-rejects ratio above 8% and blocks the feature." | Accepted | Ratio guard: claims filed in the trailing 90 days / SAFE-T refunds in the same 90 days. Above `RATIO_CAP` (6%) filing stops and the digest says why. History says 2–3.5%, so this only trips on a bug. |
| A7 | "Headless Seller Central automation: 2-step verification, captcha, bot checks, and an account-level risk if it misbehaves." | Accepted | The filer never solves a captcha or OTP it was not given. Login: a persistent browser profile Rid signs into once (`safet login`, headed); optional unattended re-login only if Rid supplies `SC_TOTP_SECRET`. Anything unexpected (sign-in page, captcha, unknown text) stops the run with screenshots and NEEDS_HUMAN. Pace: ≤ `MAX_FILES_PER_RUN` (10), 20–40 s apart, one browser, Indian business hours. |
| A8 | "Selectors written without seeing the form will break on day one." | Accepted | The form steps live in `flow.json` (role/text locators, not CSS ids), so recalibrating is a data edit. `safet calibrate ORDER` walks the form in dry-run, stopping before submit, saving a screenshot and the accessibility snapshot at each step. `FILER_MODE=dry_run` is the default. |
| A9 | "A filed claim whose return arrives later is money Amazon will claw back, and a pattern of those is the misuse signal." | Accepted | After FILED, a later UC receipt raises RETURN_AFTER_CLAIM in the digest so the claim can be withdrawn or the money returned (return_lag.md: 39 of 88 already). |
| A10 | "Duplicate filing after a crash between submit and recording the claim id." | Accepted | State goes to FILING (committed) before the submit click. A run that finds a claim stuck in FILING never re-submits it; it checks the SAFE-T listing for the order and otherwise sends it to NEEDS_HUMAN. |
| A11 | "Why not just drive Rid's own Chrome with an agent?" | Rejected for v1 | Needs the Mac awake and an agent session per day; not a continuously running harness. The Playwright flow is deterministic, auditable and runs where the data is. The agent path remains a fallback for calibration. |
| A12 | "SQLite on a container volume: lost volume = lost audit trail." | Partly | Volume is a bind mount under the compose folder (`./safet-data`), WAL mode; the digest CSV is written daily too. Postgres would add a migration story for no gain at ~40 claims a month. |
| A13 | "The SAFE-T eligibility form is the real authority, not our date math." | Accepted | The filer reads the eligibility answer. "Not eligible" stores Amazon's text and stops that claim (INELIGIBLE), which also tests our anchor over time. |

## Decisions

- Data: Fivetran Postgres (SP-API + Unicommerce) for detection, live SP-API Finances call per
  order before queueing and before filing. No Seller Central scraping for data.
- Filing: plain HTTP calls with Seller Central cookies, steps in `http_flow.json`, dry-run by default, stop on anything odd. A browser only signs in (see the 2026-12-07 rulings below).
- Approval: `APPROVAL_MODE=manual` at launch, `auto` with a value cap once the first dry runs
  look right. Web page + CLI. Every transition is an event row with actor and reason.
- Scope: SAFE-T return-not-received for FLEX / EASYSHIP / MFN. FBA claims stay in the recon.

## Rulings after the first live run (2026-12-07)

- **Receipt rule (Rid).** Amazon treats a wrong SAFE-T claim seriously, so a line is claimed only when every Unicommerce signal agrees nothing came back: no putaway code on the return or RTO package, no stock grade (GOOD/BAD_INVENTORY) on the customer-return item, no RTO receipt, no reimbursement and no SAFE-T payout or existing claim. A return that reaches the warehouse is marked in UC within 5–6 days, so courier "delivered" scans, RTO tracking and pickup states do not matter once the return has been still for 6 days. They stay on the claim as notes for the reviewer. What does hold a claim for a person (CHECK_FIRST): return/RTO activity in UC in the last 6 days (the UC row's last change, taken from `_fivetran_synced`), a UC item cancelled after packing (what UC does after a return putaway) or an unknown item status. Item status is otherwise never read, because UC leaves it stale.
- **Manual approval always (Rid).** The harness never approves a claim. Every claim waits for a person on the approval page or the CLI before the filer may submit it. The auto-approval mode from the first design is removed.
- **Flex vs FBA per line.** The channel comes from the UC items matched to that line, not the order. An AFN line with no live UC item is FBA (Unicommerce never sees FBA units), and a UC item cancelled before packing is ignored (UC cancels the Flex item when Amazon moves the unit to FBA). An unmatched Easy Ship line goes to a person.
- **Partial SAFE-T payout ends the claim.** Amazon allows one SAFE-T claim per order, so a payout on the order means a claim was already decided. 3 of 4 such orders in the first run were paid under 20% of the refund. Contesting the amount is an appeal (5 business days from the decision), which stays manual.
- **Join check.** The first run agreed with fin-engine `putaway_check.py` on all 25 put-away orders in the lookback (same join: return code = item `reverse_pickup_code`, or `shipping_package_code` for Courier Returned).

## Filing over HTTP, on vm144 (Rid, 2026-12-07)

- **HTTP, not a driven form.** Filing is the SAFE-T page's own HTTP calls (claim search, eligibility, submit) sent with `httpx` and the Seller Central cookies. A browser is used only to sign in and save cookies (`safet login`, headless Chromium). This replaces the Playwright form walk and `flow.json`. Recalibrating is still a data edit (`http_flow.json`), and the endpoints are captured from a signed-in session. Until then the flow carries `_uncalibrated: true` and live filing refuses to run.
- **Same guarantees.** dry_run sends only the read-only calls and writes the submit request to the audit unsent. FILING is committed before the submit request. After the submit request is sent, nothing is retried: a timeout, a 5xx, a sign-in redirect or an answer without a known confirmation is NEEDS_HUMAN. An expired session before the submit gets one headless re-login. Requests and responses are audited with cookies and CSRF tokens masked.
- **Runs on vm144.** The container runs on vm144, not dockerhost. It reaches the warehouse over tailscale (`100.112.109.66:5431`, as Airbyte does), so the external `cloudflared` docker network is gone from the compose file.
- **One egress IP.** Every Seller Central request, sign-in included, goes through the tinyproxy on dockerhost (`SC_PROXY`). With no `SC_PROXY` the filer and sign-in refuse to start, so a missing setting can never send traffic from vm144's own IP. SP-API calls do not use the proxy, because they are signed API calls.

## Amazon's eligibility answer comes first (2026-12-07)

- 407-5545549-9353120 was filed by hand as RNOTR-a and denied in 11 minutes. Amazon's eligibility answer for it, and for 408-0947467-1020351, is `RETURN_DELIVERED_REFUND_ISSUED`. Rid's inbox has the matching "Return Notification for Proof of Delivery" emails: both returns were handed over to our warehouse with the return OTP (2026-09-29 and 2026-10-01). An OTP handover is a receipt, whatever Unicommerce shows.
- So before a claim reaches the approval list, `queue` asks Amazon's eligibility endpoint (read-only, through the proxy) for each DUE claim. `RETURN_DELIVERED_REFUND_ISSUED` closes the claim as INELIGIBLE with the WAREHOUSE_CHECK flag (find the unit; never filed). `CLAIM_ALREADY_EXISTS` records the existing claim ID. Out-of-window closes it. `LOST_IN_TRANSIT` goes to the approver as eligible and is filed as RNOTR-a. Any other code waits for a person with Amazon's code shown. The same check runs again just before the submit.
- This supersedes "courier delivered doesn't matter" for filing: Amazon's own delivery record decides. Unicommerce still decides what we claim in the first place.
