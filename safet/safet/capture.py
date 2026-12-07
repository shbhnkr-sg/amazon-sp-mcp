"""`safet capture [ORDER]`: record the calls the SAFE-T page makes, to calibrate http_flow.json.

Uses the saved cookies and SC_PROXY. Opens Manage SAFE-T claims, records every XHR/fetch request
and answer, opens the new-claim form (/safet-claims/create-v2) and, with ORDER, picks Easy Ship / Self
Ship / Seller Flex, moves to the order box, types the order ID and presses "Check Eligibility".
It never goes past the eligibility answer and never presses Submit. It also lists the
page's script bundles and the API-looking paths in them. Output: audit/capture/<time>/ with
cookies and anti-CSRF tokens masked.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .session import SIGNIN_RX, load_session, proxy_url, pw_cookies

MASK = {"cookie", "set-cookie", "anti-csrftoken-a2z", "x-csrf-token", "csrf-token", "authorization"}
API_RX = re.compile(r"""["'`](/(?:safet[-_]?claims?|safe-t|claims?)[A-Za-z0-9_/\-{}.:?=&]*)["'`]""", re.I)


def _mask(h: dict) -> dict:
    return {k: ("***" if k.lower() in MASK else v) for k, v in h.items()}


def capture(s: Settings, order_id: str | None = None) -> Path:  # pragma: no cover - needs Amazon
    from playwright.sync_api import sync_playwright

    out = s.audit_dir / "capture" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    proxy = proxy_url(s)
    sess = load_session(s)
    calls: list[dict] = []
    scripts: set[str] = set()
    with sync_playwright() as p:
        b = p.chromium.launch(headless=s.headless, executable_path=os.environ.get("CHROMIUM_PATH") or None,
                              proxy={"server": proxy} if proxy else None,
                              args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(locale="en-IN", timezone_id="Asia/Kolkata", proxy={"server": proxy} if proxy else None, user_agent=sess["user_agent"],
                            viewport={"width": 1366, "height": 900})
        ctx.add_cookies(pw_cookies(sess["cookies"]))
        page = ctx.new_page()

        def on_response(r):
            req = r.request
            if req.resource_type == "script":
                scripts.add(r.url)
            if req.resource_type not in ("xhr", "fetch"):
                return
            try:
                body = r.text()[:20000]
            except Exception:  # noqa: BLE001
                body = ""
            calls.append({"method": req.method, "url": req.url, "request_headers": _mask(req.headers),
                          "post_data": req.post_data, "status": r.status,
                          "response_headers": _mask(r.headers), "body": body})

        page.on("response", on_response)
        steps = []
        try:
            page.goto(s.seller_central.rstrip("/") + "/safet-claims", wait_until="networkidle")
            steps.append({"step": "listing", "url": page.url})
            if SIGNIN_RX.search(page.url):
                steps.append({"stop": "sign-in page: run `safet login` first"})
                return out
            (out / "listing.html").write_text(page.content())
            page.screenshot(path=str(out / "listing.png"), full_page=True)
            # new-claim page (India): Katal components; Playwright locators reach their open shadow DOM
            page.goto(s.seller_central.rstrip("/") + "/safet-claims/create-v2", wait_until="networkidle")
            steps.append({"step": "new_claim", "url": page.url})
            (out / "new-claim.html").write_text(page.content())
            page.screenshot(path=str(out / "new-claim.png"), full_page=True)
            if order_id:
                try:
                    hdr = page.locator("div.select-header")
                    if hdr.count():
                        hdr.first.click()
                    page.get_by_text(re.compile(r"easy ship\s*/\s*self ship\s*/\s*seller flex", re.I)).first.click()
                    steps.append({"step": "fulfilment"})
                    # "Next" only moves from the channel picker to the order box; nothing is filed here.
                    # kat-button is a Katal web component: click the <button> in its shadow root.
                    page.wait_for_timeout(500)
                    clicked = False
                    for sel in ('kat-button[label="Next"] >> button', 'kat-button[label="Next"]'):
                        loc = page.locator(sel)
                        if loc.count():
                            loc.first.click()
                            clicked = True
                            break
                    if not clicked:
                        page.get_by_role("button", name=re.compile(r"^\s*next\s*$", re.I)).first.click()
                    page.wait_for_load_state("networkidle")
                    steps.append({"step": "next_to_order_box", "url": page.url})
                    (out / "order-step.html").write_text(page.content())
                    page.screenshot(path=str(out / "order-step.png"), full_page=True)
                    radio = page.locator('kat-radiobutton[value="orderId"]')
                    if radio.count():
                        radio.first.click()
                    box = page.locator('input[name="orderIdOrTrackingId"], kat-input[name="orderIdOrTrackingId"] >> input')
                    box.first.wait_for(state="visible", timeout=15000)
                    box.first.fill(order_id)
                    btn = page.locator("button.check-eligibility-btn")
                    if not btn.count():
                        btn = page.locator('kat-button[label="Check Eligibility"] >> button')
                    if not btn.count():
                        btn = page.get_by_role("button", name=re.compile(r"check eligibility", re.I))
                    btn.first.click()
                    page.wait_for_load_state("networkidle")
                    page.wait_for_timeout(3000)
                    steps.append({"step": "eligibility", "url": page.url})
                except Exception as e:  # noqa: BLE001 - capture what we have
                    steps.append({"step": "eligibility", "error": f"{type(e).__name__}: {e}"[:300]})
                (out / "eligibility.html").write_text(page.content())
                page.screenshot(path=str(out / "eligibility.png"), full_page=True)
            # API-looking paths in the page's own bundles
            paths: dict[str, list[str]] = {}
            snippets: dict[str, list[dict]] = {}
            for url in sorted(scripts):
                try:
                    txt = page.request.get(url).text()
                except Exception:  # noqa: BLE001
                    continue
                found = sorted(set(API_RX.findall(txt)))
                if found:
                    paths[url] = found
                # the code around the claim calls shows their payloads without sending anything
                for m in re.finditer(r"disputemanagement/(eligibility|getmetadata|submit)|safet-claims/claim/", txt):
                    snippets.setdefault(m.group(0), []).append(
                        {"bundle": url, "at": m.start(), "code": txt[max(0, m.start() - 3000): m.end() + 3000]})
            (out / "bundle-paths.json").write_text(json.dumps(paths, indent=1))
            (out / "bundle-snippets.json").write_text(json.dumps(snippets, indent=1))
        finally:
            (out / "calls.json").write_text(json.dumps(calls, indent=1, default=str))
            (out / "steps.json").write_text(json.dumps(steps, indent=1))
            b.close()
    return out
