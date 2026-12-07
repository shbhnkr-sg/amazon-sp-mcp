"""Seller Central SAFE-T filer (Playwright). Drives the steps in flow.json.

Rules it never breaks:
- dry_run never clicks the `submit` step.
- It never solves a captcha or an OTP it was not given; a sign-in page with no stored
  credentials, a captcha or any unmatched required outcome ends with NEEDS_LOGIN / NEEDS_HUMAN.
- `on_before_submit` is called (and must commit FILING) before the irreversible click, so a crash
  after the click can never lead to a second submission.
- Every step leaves a screenshot and the page HTML under audit/<order_id>/<timestamp>/.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from .config import Settings

RESULTS = ("FILED", "DRY_RUN_OK", "INELIGIBLE", "ALREADY_FILED", "NEEDS_LOGIN", "NEEDS_HUMAN")


class Stop(Exception):
    def __init__(self, result: str, message: str, claim_id: str | None = None):
        super().__init__(message)
        self.result, self.message, self.claim_id = result, message, claim_id


@dataclass
class FileResult:
    result: str
    message: str = ""
    claim_id: str | None = None
    audit_dir: str = ""
    steps: list[dict] = field(default_factory=list)


def load_flow(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def render(template: str, ctx: dict) -> str:
    out = template
    for k, v in ctx.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def claim_context(row, base: str, today: date) -> dict:
    lines = json.loads(row["lines_json"] or "[]")
    skus = sorted({l["sku"] for l in lines if l.get("sku")})
    refund = min((l["refund_at"][:10] for l in lines), default=row["anchor"] or "")
    days = (today - date.fromisoformat(row["anchor"])).days if row["anchor"] else ""
    return {"base": base.rstrip("/"), "order_id": row["order_id"], "skus": ", ".join(skus),
            "skus_regex": "|".join(re.escape(s) for s in skus) or "$^", "asins_regex": "$^",
            "qty": max(1, len(lines)), "refund_date": refund,
            "today": today.isoformat(), "days": days}


def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.I)


class Filer:
    def __init__(self, settings: Settings, mode: str | None = None, flow: dict | None = None):
        self.s = settings
        self.mode = mode or settings.filer_mode
        self.flow = flow or load_flow(settings.flow_path)
        self._pw = self._browser = self.ctx = None

    # -- browser lifecycle -----------------------------------------------------------------------
    @property
    def state_file(self) -> Path:
        return self.s.data_dir / "seller-central-state.json"

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        exe = os.environ.get("CHROMIUM_PATH") or None
        self._browser = self._pw.chromium.launch(headless=self.s.headless, executable_path=exe)
        kw = {"storage_state": str(self.state_file)} if self.state_file.exists() else {}
        self.ctx = self._browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata",
                                             viewport={"width": 1366, "height": 900}, **kw)
        self.ctx.set_default_timeout(15000)
        return self

    def __exit__(self, *exc):
        try:
            if self.ctx is not None:
                self.state_file.parent.mkdir(parents=True, exist_ok=True)
                self.ctx.storage_state(path=str(self.state_file))
        finally:
            for x in (self.ctx, self._browser):
                try:
                    x and x.close()
                except Exception:  # noqa: BLE001
                    pass
            self._pw and self._pw.stop()

    # -- helpers ---------------------------------------------------------------------------------
    def _snap(self, page, out: Path, n: int, name: str) -> None:
        out.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(path=str(out / f"{n:02d}-{name}.png"), full_page=True)
            (out / f"{n:02d}-{name}.html").write_text(page.content())
        except Exception:  # noqa: BLE001 - audit must not break filing
            pass

    def _body(self, page) -> str:
        try:
            return page.inner_text("body", timeout=5000)
        except Exception:  # noqa: BLE001
            return ""

    def _guard(self, page) -> None:
        if re.search(self.flow["signin_url_pattern"], page.url):
            self._login(page)
        if _rx(self.flow["captcha_pattern"]).search(self._body(page)):
            raise Stop("NEEDS_HUMAN", "captcha shown; a person must sign in")

    def _login(self, page) -> None:
        """Unattended sign-in only with credentials Rid put in safet.env. Anything else stops."""
        email, pw, totp = (os.environ.get(k, "") for k in ("SC_EMAIL", "SC_PASSWORD", "SC_TOTP_SECRET"))
        if not (email and pw):
            raise Stop("NEEDS_LOGIN", "Seller Central session expired; run `safet login`")
        box = page.get_by_label(_rx("email|mobile"))
        if box.count():
            box.first.fill(email)
            page.get_by_role("button", name=_rx("continue")).first.click()
        page.get_by_label(_rx("password")).first.fill(pw)
        page.get_by_role("button", name=_rx("sign in")).first.click()
        page.wait_for_load_state("domcontentloaded")
        if re.search("/ap/mfa", page.url) or page.get_by_label(_rx("otp|code")).count():
            if not totp:
                raise Stop("NEEDS_LOGIN", "two-step code requested and no SC_TOTP_SECRET set")
            import pyotp

            page.get_by_label(_rx("otp|code")).first.fill(pyotp.TOTP(totp).now())
            page.get_by_role("button", name=_rx("sign in|submit|verify")).first.click()
            page.wait_for_load_state("domcontentloaded")
        if re.search(self.flow["signin_url_pattern"], page.url):
            raise Stop("NEEDS_LOGIN", "sign-in did not complete (Amazon asked for more)")

    def _by_role(self, page, roles: str, pattern: str):
        rx = _rx(pattern)
        for role in roles.split("|"):
            loc = page.get_by_role(role, name=rx)
            if loc.count():
                return loc.first
        return None

    def _find_field(self, page, label: str):
        rx = _rx(label)
        for loc in (page.get_by_label(rx), page.get_by_placeholder(rx), page.get_by_role("textbox", name=rx)):
            if loc.count():
                return loc.first
        return None

    def _choose(self, page, pattern: str) -> bool:
        rx = _rx(pattern)
        for role in ("radio", "option", "menuitem"):
            loc = page.get_by_role(role, name=rx)
            if loc.count():
                loc.first.click()
                return True
        for sel in page.locator("select").all():
            for opt in sel.locator("option").all():
                text = (opt.text_content() or "").strip()
                if rx.search(text):
                    sel.select_option(label=text)
                    return True
        loc = page.get_by_text(rx)
        if loc.count():
            loc.first.click()
            return True
        return False

    def _scoped(self, page, scope: str) -> str:
        sel = {"table": "table, [role=table]", "grid": "[role=grid]", "list": "[role=list], ul"}
        css = ", ".join(sel[k] for k in scope.split("|") if k in sel)
        try:
            return "\n".join(page.locator(css).all_inner_texts())
        except Exception:  # noqa: BLE001
            return ""

    def _outcome(self, page, step: dict, ctx: dict):
        deadline = time.monotonic() + step.get("wait_ms", 5000) / 1000
        while True:
            body = self._scoped(page, step["scope"]) if step.get("scope") else self._body(page)
            for o in step["outcomes"]:
                m = _rx(render(o["pattern"], ctx)).search(body)
                if m:
                    cap = m.group(o["capture"]) if o.get("capture") else None
                    return o["result"], m.group(0)[:300], cap
            if time.monotonic() >= deadline:
                return None, "", None
            page.wait_for_timeout(500)

    # -- one claim -------------------------------------------------------------------------------
    def file(self, row, today: date | None = None,
             on_before_submit: Callable[[], bool] | None = None) -> FileResult:
        today = today or date.today()
        ctx = claim_context(row, self.s.seller_central, today)
        ctx["description"] = render(self.flow["description"], ctx)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = self.s.audit_dir / row["order_id"] / f"{stamp}-{self.mode}"
        log: list[dict] = []
        page = self.ctx.new_page()
        n = 0
        try:
            page.goto(render(self.flow["start_url"], ctx), wait_until="domcontentloaded")
            self._guard(page)
            self._snap(page, out, n, "start")
            for step in self.flow["steps"]:
                n += 1
                name, act = step["name"], step["action"]
                entry = {"step": name, "action": act}
                if act == "click":
                    loc = self._by_role(page, step.get("role", "button"), render(step["pattern"], ctx))
                    if loc is None:
                        if step.get("optional"):
                            entry["skipped"] = True
                            log.append(entry)
                            continue
                        raise Stop("NEEDS_HUMAN", f"step {name}: no {step.get('role')} matching {step['pattern']!r}")
                    loc.click()
                    page.wait_for_load_state("domcontentloaded")
                elif act == "fill":
                    loc = self._find_field(page, step["label"])
                    if loc is None:
                        if step.get("optional"):
                            entry["skipped"] = True
                            log.append(entry)
                            continue
                        raise Stop("NEEDS_HUMAN", f"step {name}: no field labelled {step['label']!r}")
                    loc.fill(render(step["value"], ctx))
                    if step.get("press"):
                        loc.press(step["press"])
                        page.wait_for_load_state("domcontentloaded")
                elif act == "check":
                    loc = self._by_role(page, step.get("role", "checkbox"), render(step["pattern"], ctx))
                    if loc is None and not step.get("optional"):
                        raise Stop("NEEDS_HUMAN", f"step {name}: nothing to tick for {step['pattern']!r}")
                    if loc is not None:
                        loc.check()
                elif act == "choose":
                    if not self._choose(page, render(step["pattern"], ctx)) and not step.get("optional"):
                        raise Stop("NEEDS_HUMAN", f"step {name}: no choice matching {step['pattern']!r}")
                elif act == "outcome":
                    res, text, cap = self._outcome(page, step, ctx)
                    entry.update(result=res, text=text)
                    if res == "FILED":
                        self._snap(page, out, n, name)
                        log.append(entry)
                        return FileResult("FILED", text, cap, str(out), log)
                    if res:
                        raise Stop(res, text, cap)
                    if step.get("required"):
                        raise Stop("NEEDS_HUMAN", f"step {name}: no expected message after {step.get('wait_ms')} ms")
                elif act == "screenshot":
                    pass
                elif act == "submit":
                    loc = self._by_role(page, step.get("role", "button"), step["pattern"])
                    if loc is None:
                        raise Stop("NEEDS_HUMAN", f"submit button matching {step['pattern']!r} not found")
                    if self.mode != "live":
                        self._snap(page, out, n, "dry-run-stop")
                        log.append({**entry, "skipped": "dry_run"})
                        return FileResult("DRY_RUN_OK", "walked the form; stopped before submit", None, str(out), log)
                    if on_before_submit is not None and not on_before_submit():
                        raise Stop("NEEDS_HUMAN", "claim state changed before submit; not submitted")
                    loc.click()
                    entry["clicked"] = True
                    page.wait_for_load_state("domcontentloaded")
                else:
                    raise Stop("NEEDS_HUMAN", f"unknown flow action {act!r}")
                self._guard(page)
                self._snap(page, out, n, name)
                log.append(entry)
            return FileResult("NEEDS_HUMAN", "flow ended without a confirmation", None, str(out), log)
        except Stop as e:
            self._snap(page, out, n + 1, f"stop-{e.result.lower()}")
            return FileResult(e.result, e.message, e.claim_id, str(out), log)
        except Exception as e:  # noqa: BLE001 - any surprise is a human's job
            self._snap(page, out, n + 1, "error")
            return FileResult("NEEDS_HUMAN", f"{type(e).__name__}: {e}"[:400], None, str(out), log)
        finally:
            out.mkdir(parents=True, exist_ok=True)
            (out / "steps.json").write_text(json.dumps({"mode": self.mode, "steps": log}, indent=1, default=str))
            page.close()


def interactive_login(settings: Settings, timeout_s: int = 600) -> bool:  # pragma: no cover - manual
    """Open a visible browser on Seller Central; the person signs in; the session is saved."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=False)
        ctx = b.new_context(locale="en-IN", timezone_id="Asia/Kolkata")
        page = ctx.new_page()
        page.goto(settings.seller_central.rstrip("/") + "/home")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if "sellercentral" in page.url and not re.search(r"/ap/", page.url):
                page.wait_for_timeout(3000)
                path = settings.data_dir / "seller-central-state.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                ctx.storage_state(path=str(path))
                b.close()
                return True
            page.wait_for_timeout(1000)
        b.close()
        return False
