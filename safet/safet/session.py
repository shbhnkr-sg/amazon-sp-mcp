"""Seller Central session: cookies, the egress proxy, and the only place a browser is used (sign-in).

Filing is plain HTTP (http_filer.py). A browser is started only to sign in and harvest cookies:
- `safet login` runs headless Chromium on vm144 with SC_EMAIL / SC_PASSWORD / SC_TOTP_SECRET from
  safet.env (the harness never asks a person for them and never prints them);
- `safet import-cookies FILE` takes a cookie export from a browser a person signed in with.
Both write data_dir/seller-central-session.json: {"cookies": [...], "user_agent": ..., "saved_at": ...}.

Every Seller Central request, the sign-in browser included, goes through SC_PROXY (the tinyproxy on
dockerhost), so Amazon sees one steady egress IP. With no SC_PROXY the session refuses to start;
SC_PROXY=direct opts out explicitly (tests, local runs).
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from http.cookiejar import Cookie
from pathlib import Path

from .config import Settings

DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
SIGNIN_RX = re.compile(r"/ap/(signin|mfa|cvf|challenge)")


class NoProxy(RuntimeError):
    pass


class LoginFailed(Exception):
    def __init__(self, result: str, message: str):
        super().__init__(message)
        self.result, self.message = result, message


def proxy_url(s: Settings) -> str | None:
    """The proxy for every Seller Central request, or None for SC_PROXY=direct."""
    p = (s.sc_proxy or "").strip()
    if not p:
        raise NoProxy("SC_PROXY is not set: Seller Central calls must go through the dockerhost tinyproxy "
                      "(set SC_PROXY=http://100.112.109.66:8888, or SC_PROXY=direct to opt out)")
    return None if p.lower() == "direct" else p


# -- cookie file --------------------------------------------------------------------------------
def load_session(s: Settings) -> dict:
    p = s.session_path
    if not p.exists():
        return {"cookies": [], "user_agent": DEFAULT_UA}
    d = json.loads(p.read_text())
    d.setdefault("user_agent", DEFAULT_UA)
    return d


def save_session(s: Settings, cookies: list[dict], user_agent: str | None = None, source: str = "") -> Path:
    old = load_session(s)
    p = s.session_path
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"cookies": cookies, "user_agent": user_agent or old["user_agent"],
                               "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "source": source}, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return p


def to_jar(cookies: list[dict]):
    import httpx

    jar = httpx.Cookies()
    for c in cookies:
        jar.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
    return jar


def from_jar(jar) -> list[dict]:
    out = []
    for c in jar.jar:  # http.cookiejar.Cookie
        c: Cookie
        out.append({"name": c.name, "value": c.value or "", "domain": c.domain, "path": c.path or "/",
                    "expires": c.expires if c.expires else -1, "secure": bool(c.secure),
                    "httpOnly": bool(c.has_nonstandard_attr("HttpOnly"))})
    return out


def import_cookies(s: Settings, path: Path) -> int:
    """Accepts a Playwright storage_state, a JSON cookie list (Cookie-Editor / EditThisCookie export)
    or a Netscape cookies.txt. Keeps amazon.in cookies only."""
    text = Path(path).read_text()
    cookies: list[dict] = []
    try:
        d = json.loads(text)
        items = d.get("cookies", []) if isinstance(d, dict) else d
        for c in items:
            cookies.append({"name": c["name"], "value": c["value"], "domain": c.get("domain", ""),
                            "path": c.get("path", "/"),
                            "expires": c.get("expires", c.get("expirationDate", -1)) or -1,
                            "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly"))})
    except json.JSONDecodeError:
        for line in text.splitlines():
            http_only = line.startswith("#HttpOnly_")
            if http_only:
                line = line[len("#HttpOnly_"):]
            if not line.strip() or line.startswith("#"):
                continue
            f = line.split("\t")
            if len(f) >= 7:
                cookies.append({"name": f[5], "value": f[6], "domain": f[0], "path": f[2],
                                "expires": int(f[4] or -1), "secure": f[3].upper() == "TRUE", "httpOnly": http_only})
    cookies = [c for c in cookies if c["domain"].lstrip(".").endswith("amazon.in")]
    if not cookies:
        raise ValueError("no amazon.in cookies in that file")
    save_session(s, cookies, source=f"import:{Path(path).name}")
    return len(cookies)


# -- the one browser: sign in -------------------------------------------------------------------
def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.I)


def browser_login(s: Settings, timeout_s: int = 120) -> int:  # pragma: no cover - needs Amazon
    """Headless sign-in through the proxy with the SC_* credentials from safet.env; saves cookies.
    Raises LoginFailed(NEEDS_LOGIN | NEEDS_HUMAN). Never solves a captcha."""
    from playwright.sync_api import sync_playwright

    email, pw, totp = (os.environ.get(k, "") for k in ("SC_EMAIL", "SC_PASSWORD", "SC_TOTP_SECRET"))
    if not (email and pw):
        raise LoginFailed("NEEDS_LOGIN", "Seller Central session expired and SC_EMAIL / SC_PASSWORD are not set; "
                                         "run `safet login` with them, or `safet import-cookies`")
    proxy = proxy_url(s)
    sess = load_session(s)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=s.headless, executable_path=os.environ.get("CHROMIUM_PATH") or None,
                              proxy={"server": proxy} if proxy else None)
        try:
            ctx = b.new_context(locale="en-IN", timezone_id="Asia/Kolkata", user_agent=sess["user_agent"],
                                viewport={"width": 1366, "height": 900})
            if sess["cookies"]:  # keeps the device cookie, so Amazon sees a known browser
                ctx.add_cookies([{k: v for k, v in c.items() if k in ("name", "value", "domain", "path")}
                                 for c in sess["cookies"] if c.get("domain")])
            ctx.set_default_timeout(20000)
            page = ctx.new_page()
            page.goto(s.seller_central.rstrip("/") + "/home", wait_until="domcontentloaded")
            if SIGNIN_RX.search(page.url):
                body = page.inner_text("body")
                if _rx("captcha|enter the characters|solve this puzzle").search(body):
                    raise LoginFailed("NEEDS_HUMAN", "Amazon showed a captcha at sign-in")
                box = page.get_by_label(_rx("email|mobile"))
                if box.count() and box.first.is_visible():
                    box.first.fill(email)
                    page.get_by_role("button", name=_rx("continue")).first.click()
                page.get_by_label(_rx("password")).first.fill(pw)
                page.get_by_role("button", name=_rx("sign in")).first.click()
                page.wait_for_load_state("domcontentloaded")
                if re.search("/ap/mfa", page.url) or page.get_by_label(_rx("otp|code")).count():
                    if not totp:
                        raise LoginFailed("NEEDS_LOGIN", "Amazon asked for a two-step code and SC_TOTP_SECRET is not set")
                    import pyotp

                    page.get_by_label(_rx("otp|code")).first.fill(pyotp.TOTP(totp).now())
                    page.get_by_role("button", name=_rx("sign in|submit|verify")).first.click()
                    page.wait_for_load_state("domcontentloaded")
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:  # account / marketplace pickers settle on a sellercentral page
                if "sellercentral" in page.url and not SIGNIN_RX.search(page.url):
                    break
                if _rx("captcha|enter the characters|solve this puzzle").search(page.inner_text("body")):
                    raise LoginFailed("NEEDS_HUMAN", "Amazon showed a captcha at sign-in")
                page.wait_for_timeout(1000)
            else:
                raise LoginFailed("NEEDS_LOGIN", "sign-in did not complete (Amazon asked for more)")
            cookies = ctx.cookies()
            ua = page.evaluate("navigator.userAgent")
        finally:
            b.close()
    save_session(s, cookies, ua, source="browser_login")
    return len(cookies)
