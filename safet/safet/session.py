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


def pw_cookies(cookies: list[dict]) -> list[dict]:
    """Saved cookies in the shape Playwright's add_cookies accepts. Keeps secure / httpOnly /
    sameSite / expires: Chrome rejects __Host- and __Secure- cookies without `secure`, and a
    __Host- cookie must be set by URL (no Domain attribute)."""
    out = []
    for c in cookies:
        if not c.get("name") or not c.get("domain"):
            continue
        d = {"name": c["name"], "value": c.get("value", ""), "secure": bool(c.get("secure")),
             "httpOnly": bool(c.get("httpOnly"))}
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            d["expires"] = float(exp)
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            d["sameSite"] = c["sameSite"]
        if c["name"].startswith(("__Host-", "__Secure-")):
            d["secure"] = True
        if c["name"].startswith("__Host-"):
            d["url"] = "https://" + c["domain"].lstrip(".") + "/"
        else:
            d["domain"], d["path"] = c["domain"], c.get("path") or "/"
        out.append(d)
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


# -- credentials ------------------------------------------------------------------------------
SECRET_KEYS = {"email": ("SC_EMAIL", "amazon_email"), "password": ("SC_PASSWORD", "amazon_password"),
               "totp": ("SC_TOTP_SECRET", "amazon_totp_secret")}


def credentials() -> dict:
    """SC_EMAIL / SC_PASSWORD / SC_TOTP_SECRET, else SC_SECRETS_FILE: a JSON file with the
    amazon-auto-review key names (amazon_email, amazon_password, amazon_totp_secret).
    Values are never logged."""
    out = {k: os.environ.get(env, "") for k, (env, _) in SECRET_KEYS.items()}
    path = os.environ.get("SC_SECRETS_FILE", "")
    if path and Path(path).is_file() and not all(out.values()):
        d = json.loads(Path(path).read_text())
        for k, (_, key) in SECRET_KEYS.items():
            out[k] = out[k] or str(d.get(key) or "")
    return out


# -- the one browser: sign in -------------------------------------------------------------------
# The same sign-in path as amazon-auto-review on findtrades: email -> continue -> password ->
# TOTP -> account picker (India). Headed Chromium under Xvfb in the container, like that bot's
# visible browser, with the automation flag off.
CAPTCHA_RX = re.compile(r"captcha|enter the characters|solve this puzzle", re.I)


def _visible(page, sel: str, timeout_ms: int = 8000) -> bool:
    try:
        page.locator(sel).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:  # noqa: BLE001
        return False


def _check_captcha(page) -> None:
    try:
        if CAPTCHA_RX.search(page.inner_text("body", timeout=3000)):
            raise LoginFailed("NEEDS_HUMAN", "Amazon showed a captcha at sign-in")
    except LoginFailed:
        raise
    except Exception:  # noqa: BLE001
        pass


def _debug(s: Settings, page) -> str:
    """Screenshot + HTML of the page Amazon stopped on (no cookies), and a one-line summary."""
    from urllib.parse import urlparse

    out = s.data_dir / "login-debug" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        out.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out / "page.png"), full_page=True)
        (out / "page.html").write_text(page.content())
        u = urlparse(page.url)
        heading = " / ".join(x.strip() for x in page.locator("h1, h2, h4").all_inner_texts()[:3])
        return f"{u.netloc}{u.path} [{page.title()}] {heading[:160]} (saved {out})"
    except Exception as e:  # noqa: BLE001
        return f"(no page details: {type(e).__name__})"


def browser_login(s: Settings, timeout_s: int = 120) -> int:  # pragma: no cover - needs Amazon
    """Sign in through the proxy with the stored credentials and save the cookies.
    Raises LoginFailed(NEEDS_LOGIN | NEEDS_HUMAN). Never solves a captcha."""
    from playwright.sync_api import sync_playwright

    cred = credentials()
    if not (cred["email"] and cred["password"]):
        raise LoginFailed("NEEDS_LOGIN", "Seller Central session expired and no sign-in credentials are set "
                                         "(SC_SECRETS_FILE or SC_EMAIL / SC_PASSWORD); or run `safet import-cookies`")
    proxy = proxy_url(s)
    sess = load_session(s)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=s.headless, executable_path=os.environ.get("CHROMIUM_PATH") or None,
                              proxy={"server": proxy} if proxy else None,
                              args=["--disable-blink-features=AutomationControlled"])
        try:
            ctx = b.new_context(locale="en-IN", timezone_id="Asia/Kolkata", proxy={"server": proxy} if proxy else None, viewport={"width": 1366, "height": 900})
            if sess["cookies"]:  # keeps the device cookie, so Amazon sees a known browser
                ctx.add_cookies(pw_cookies(sess["cookies"]))
            ctx.set_default_timeout(20000)
            page = ctx.new_page()
            page.goto(s.seller_central.rstrip("/") + "/gp/homepage.html", wait_until="domcontentloaded")
            if SIGNIN_RX.search(page.url):
                _check_captcha(page)
                if _visible(page, "#ap_email", 4000):
                    page.fill("#ap_email", cred["email"])
                    if _visible(page, "#continue", 2000):
                        page.click("#continue")
                if not _visible(page, "#ap_password"):
                    _check_captcha(page)
                    raise LoginFailed("NEEDS_HUMAN", "no password box on the sign-in page")
                page.fill("#ap_password", cred["password"])
                page.click("#signInSubmit")
                page.wait_for_load_state("domcontentloaded")
                if _visible(page, "#auth-mfa-otpcode", 10000):
                    if not cred["totp"]:
                        raise LoginFailed("NEEDS_LOGIN", "Amazon asked for a two-step code and no TOTP secret is set")
                    import pyotp

                    page.fill("#auth-mfa-otpcode", pyotp.TOTP(cred["totp"]).now())
                    page.click("#auth-signin-button")
                    page.wait_for_load_state("domcontentloaded")
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if SIGNIN_RX.search(page.url):
                    _check_captcha(page)
                elif "sellercentral" in page.url:
                    india = page.get_by_role("button", name="India", exact=True)
                    if india.count():  # account / marketplace picker
                        india.first.click()
                        page.locator(".full-page-account-switcher-button").first.click()
                        page.wait_for_load_state("domcontentloaded")
                        continue
                    if not re.search(r"account-switcher|/ap/", page.url):
                        break
                page.wait_for_timeout(1000)
            else:
                raise LoginFailed("NEEDS_LOGIN", "sign-in did not complete (Amazon asked for more): "
                                  + _debug(s, page))
            page.wait_for_timeout(2000)
            cookies = ctx.cookies()
            ua = page.evaluate("navigator.userAgent")
        finally:
            b.close()
    save_session(s, cookies, ua, source="browser_login")
    return len(cookies)
