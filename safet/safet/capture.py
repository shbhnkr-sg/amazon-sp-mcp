"""`safet capture [ORDER]`: record the calls the SAFE-T page makes, to calibrate http_flow.json.

Uses the saved cookies and SC_PROXY. Opens Manage SAFE-T claims, records every XHR/fetch request
and answer, opens the new-claim form and, with ORDER, types the order ID and presses only a
"check eligibility" / "search" button. It never presses Continue, Next or Submit. It also lists the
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
from .session import SIGNIN_RX, load_session, proxy_url

MASK = {"cookie", "set-cookie", "anti-csrftoken-a2z", "x-csrf-token", "csrf-token", "authorization"}
API_RX = re.compile(r"""["'`](/(?:safet[-_]?claims?|safe-t|claims?)[A-Za-z0-9_/\-{}.:?=&]*)["'`]""", re.I)
SAFE_BUTTON = re.compile(r"check eligibility|^\s*search\s*$|^\s*check\s*$", re.I)
NEVER = re.compile(r"submit|continue|next|confirm|file claim", re.I)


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
        ctx.add_cookies([{k: v for k, v in c.items() if k in ("name", "value", "domain", "path")}
                         for c in sess["cookies"] if c.get("domain")])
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
            page.goto(s.seller_central.rstrip("/") + "/safet-claims/listing", wait_until="networkidle")
            steps.append({"step": "listing", "url": page.url})
            if SIGNIN_RX.search(page.url):
                steps.append({"stop": "sign-in page: run `safet login` first"})
                return out
            (out / "listing.html").write_text(page.content())
            page.screenshot(path=str(out / "listing.png"), full_page=True)
            new = page.get_by_role("button", name=re.compile(r"file a new", re.I))
            if not new.count():
                new = page.get_by_role("link", name=re.compile(r"file a new", re.I))
            if new.count():
                new.first.click()
                page.wait_for_load_state("networkidle")
                steps.append({"step": "new_claim", "url": page.url})
                (out / "new-claim.html").write_text(page.content())
                page.screenshot(path=str(out / "new-claim.png"), full_page=True)
            if order_id:
                box = None
                for loc in (page.get_by_label(re.compile(r"order", re.I)),
                            page.get_by_placeholder(re.compile(r"order", re.I))):
                    if loc.count():
                        box = loc.first
                        break
                if box is not None:
                    box.fill(order_id)
                    for btn in page.get_by_role("button").all():
                        name = (btn.text_content() or "").strip()
                        if SAFE_BUTTON.search(name) and not NEVER.search(name):
                            btn.click()
                            page.wait_for_load_state("networkidle")
                            steps.append({"step": "eligibility", "button": name, "url": page.url})
                            break
                    (out / "eligibility.html").write_text(page.content())
                    page.screenshot(path=str(out / "eligibility.png"), full_page=True)
            # API-looking paths in the page's own bundles
            paths: dict[str, list[str]] = {}
            for url in sorted(scripts):
                try:
                    txt = page.request.get(url).text()
                except Exception:  # noqa: BLE001
                    continue
                found = sorted(set(API_RX.findall(txt)))
                if found:
                    paths[url] = found
            (out / "bundle-paths.json").write_text(json.dumps(paths, indent=1))
        finally:
            (out / "calls.json").write_text(json.dumps(calls, indent=1, default=str))
            (out / "steps.json").write_text(json.dumps(steps, indent=1))
            b.close()
    return out
