"""Seller Central SAFE-T filer over plain HTTP. Runs the request steps in http_flow.json.

A browser is never used here; cookies come from session.py (headless sign-in on vm144 or an
import). Every request goes through SC_PROXY (dockerhost tinyproxy).

Rules it never breaks:
- dry_run never sends a step marked "submit"; it writes the request it would have sent to the audit.
- `on_before_submit` is called (and must commit FILING) before the submit request is sent, so a
  crash or a timeout after sending can never lead to a second submission.
- An expired session before submit triggers at most one headless re-login; after submit nothing is
  retried: any unclear answer is NEEDS_HUMAN.
- Every request and response is written to audit/<order_id>/<timestamp>/ with cookies and
  anti-CSRF tokens masked.

Flow format (http_flow.json):
  {"headers": {...}, "signin_url_pattern": "...",
   "steps": [{"name", "method", "url", "params"?, "json"?, "form"?, "headers"?, "submit"?: true,
              "save"?: {"var": {"regex": "...", "group"?: 1} | {"json": "a.b[0].c"} | {"cookie": "name"}},
              "outcomes"?: [{"pattern"?: regex, "status"?: [codes], "result", "capture"?: n}],
              "required"?: true, "expect_status"?: [200]}]}
Strings are templates: {order_id}, {qty}, {skus}, {refund_date}, {description}, {base} and any saved
var. A string that is exactly "{var}" becomes the raw value (list, number, object).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .session import (
    SIGNIN_RX,
    LoginFailed,
    browser_login,
    from_jar,
    load_session,
    proxy_url,
    save_session,
    to_jar,
)

RESULTS = ("FILED", "DRY_RUN_OK", "INELIGIBLE", "ALREADY_FILED", "WAREHOUSE_CHECK", "NEEDS_LOGIN", "NEEDS_HUMAN")
MASK_HEADERS = {"cookie", "set-cookie", "anti-csrftoken-a2z", "x-csrf-token", "csrf-token", "authorization"}


class Stop(Exception):
    def __init__(self, result: str, message: str, claim_id: str | None = None):
        super().__init__(message)
        self.result, self.message, self.claim_id = result, message, claim_id


class Expired(Exception):
    pass


@dataclass
class FileResult:
    result: str
    message: str = ""
    claim_id: str | None = None
    audit_dir: str = ""
    steps: list[dict] = field(default_factory=list)


def load_flow(path: Path) -> dict:
    return json.loads(Path(path).read_text())


_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def render(tpl: Any, ctx: dict) -> Any:
    if isinstance(tpl, str):
        m = _VAR.fullmatch(tpl)
        if m and m.group(1) in ctx:
            return ctx[m.group(1)]
        return _VAR.sub(lambda m: str(ctx[m.group(1)]) if m.group(1) in ctx else m.group(0), tpl)
    if isinstance(tpl, list):
        return [render(x, ctx) for x in tpl]
    if isinstance(tpl, dict):
        return {k: render(v, ctx) for k, v in tpl.items()}
    return tpl


def json_path(obj: Any, path: str) -> Any:
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if obj is None:
            return None
        if part.startswith("["):
            i = int(part[1:-1])
            obj = obj[i] if isinstance(obj, list) and len(obj) > i else None
        else:
            obj = obj.get(part) if isinstance(obj, dict) else None
    return obj


def _dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _dicts(v)


def _own_text(d: dict) -> str:
    """A dict's own scalar values (JSON-string values expanded), not its children's."""
    parts = []
    for v in d.values():
        if isinstance(v, str) and v[:1] in "{[":
            try:
                v = json.dumps(json.loads(v))
            except ValueError:
                pass
        if not isinstance(v, (dict, list)):
            parts.append(str(v))
    return " | ".join(parts)


def find(doc: Any, spec: dict, ctx: dict) -> Any:
    """Pick one value out of a JSON answer: among the dicts under spec["in"] (a json_path, or the
    whole answer) that have the key spec["take"], keep those whose own values match spec["match"]
    (a template regex). One distinct value -> it; a single candidate with no match needed -> it;
    none or several -> None (the caller stops)."""
    root = json_path(doc, spec["in"]) if spec.get("in") else doc
    take = spec["take"]
    cands = [d for d in _dicts(root) if take in d]
    for k, v in (spec.get("where") or {}).items():
        cands = [d for d in cands if str(d.get(k)) == str(render(v, ctx))]
    if spec.get("match"):
        rx = re.compile(render(spec["match"], ctx), re.I)
        text = (lambda d: json.dumps(d)) if spec.get("deep") else _own_text
        hits = [d for d in cands if rx.search(text(d))]
        if not hits and spec.get("single_ok") and len(cands) == 1:
            hits = cands
    else:
        hits = cands
    vals = []
    for d in hits:
        if d[take] not in vals:
            vals.append(d[take])
    return vals[0] if len(vals) == 1 else None


def claim_context(row, base: str, today: date) -> dict:
    lines = json.loads(row["lines_json"] or "[]")
    skus = sorted({l["sku"] for l in lines if l.get("sku")})
    refund = min((l["refund_at"][:10] for l in lines if l.get("refund_at")), default=row["anchor"] or "")
    days = (today - date.fromisoformat(row["anchor"])).days if row["anchor"] else ""
    items = [{"sku": l.get("sku"), "order_item_id": l.get("order_item_id"), "quantity": int(l.get("qty") or 1)}
             for l in lines]
    first = lines[0] if lines else {}
    return {"base": base.rstrip("/"), "order_id": row["order_id"], "skus": ", ".join(skus),
            "sku_rx": "|".join(re.escape(s) for s in skus) or "$^",
            "order_item_id": first.get("order_item_id") or "", "sku": first.get("sku") or "",
            "items": items, "qty": sum(i["quantity"] for i in items) or 1, "refund_date": refund,
            "today": today.isoformat(), "days": days}


def _mask_headers(h) -> dict:
    return {k: ("***" if k.lower() in MASK_HEADERS else v) for k, v in dict(h).items()}


class HttpFiler:
    def __init__(self, settings: Settings, mode: str | None = None, flow: dict | None = None,
                 login: Callable[[Settings], int] = browser_login, lenient: bool = False):
        self.s = settings
        self.lenient = lenient  # calibrate: keep going when a value can't be read, to see every answer
        self.mode = mode or settings.filer_mode
        self.flow = flow or load_flow(settings.flow_path)
        self._login = login
        self._relogged = False
        self.client = None

    # -- lifecycle -------------------------------------------------------------------------------
    def _open(self):
        import httpx

        sess = load_session(self.s)
        headers = {"user-agent": sess["user_agent"], "accept-language": "en-IN,en;q=0.9",
                   **self.flow.get("headers", {})}
        self.client = httpx.Client(proxy=proxy_url(self.s), cookies=to_jar(sess["cookies"]), headers=headers,
                                   follow_redirects=True, trust_env=False,
                                   timeout=httpx.Timeout(30.0, connect=15.0))

    def _close(self, save: bool = True):
        if self.client is None:
            return
        try:
            if save:
                save_session(self.s, from_jar(self.client.cookies), source="http_filer")
        finally:
            self.client.close()
            self.client = None

    def __enter__(self):
        self._open()
        return self

    def __exit__(self, *exc):
        self._close()

    def relogin(self) -> None:
        self._close()
        self._login(self.s)
        self._open()

    # -- one request -----------------------------------------------------------------------------
    def _send(self, step: dict, ctx: dict, out: Path, n: int) -> "httpx.Response":  # noqa: F821
        req = {"method": step.get("method", "GET").upper(), "url": render(step["url"], ctx)}
        for k in ("params", "json", "form", "headers"):
            if k in step:
                req[k] = render(step[k], ctx)
        if "headers" in req:  # an optional saved value that was absent drops its header
            req["headers"] = {k: str(v) for k, v in req["headers"].items() if v is not None}
        self._audit(out, n, step["name"], "request", {
            **{k: v for k, v in req.items() if k != "headers"},
            "headers": _mask_headers(req.get("headers", {}))})
        kw = {"params": req.get("params"), "headers": req.get("headers")}
        if "json" in req:
            kw["json"] = req["json"]
        if "form" in req:
            kw["data"] = req["form"]
        r = self.client.request(req["method"], req["url"], **kw)
        self._audit(out, n, step["name"], "response", {
            "status": r.status_code, "url": str(r.url), "headers": _mask_headers(r.headers),
            "body": r.text[:200_000]})
        pattern = self.flow.get("signin_url_pattern")
        if (pattern and re.search(pattern, str(r.url))) or SIGNIN_RX.search(str(r.url)) or r.status_code == 401:
            raise Expired(f"step {step['name']}: Seller Central sent the sign-in page")
        return r

    def _audit(self, out: Path, n: int, name: str, kind: str, data: dict) -> None:
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{n:02d}-{name}.{kind}.json").write_text(json.dumps(data, indent=1, default=str))

    def _save(self, step: dict, r, ctx: dict) -> None:
        for var, how in step.get("save", {}).items():
            val = None
            if "regex" in how:
                m = re.search(how["regex"], r.text, re.I | re.S)
                val = m.group(how.get("group", 1)) if m else None
            elif "json" in how:
                try:
                    val = json_path(r.json(), how["json"])
                except ValueError:
                    val = None
            elif "cookie" in how:
                val = r.cookies.get(how["cookie"]) or None
            elif "map" in how:
                m = how["map"]
                key = ctx.get(m["var"])
                val = m["table"].get(str(key))
                if val == "WAREHOUSE_CHECK":
                    raise Stop("WAREHOUSE_CHECK", f"Amazon says {key}: the return was handed over to us "
                                                  "(OTP-confirmed delivery); check the warehouse, don't file")
                if val is None or val == "HOLD":
                    raise Stop(m.get("else", "NEEDS_HUMAN"),
                               f"Amazon says {m['var']}={key}: {m.get('why', 'no filing rule for it')}; left for a person")
            elif "find" in how:
                try:
                    val = find(r.json(), how["find"], ctx)
                except ValueError:
                    val = None
            if val is None and not how.get("optional") and not self.lenient:
                raise Stop("NEEDS_HUMAN", f"step {step['name']}: could not read {var} from the response")
            ctx[var] = val

    @staticmethod
    def _outcome(step: dict, r, ctx: dict):
        for o in step.get("outcomes", []):
            if "status" in o and r.status_code not in o["status"]:
                continue
            if "pattern" in o:
                m = re.search(render(o["pattern"], ctx), r.text, re.I | re.S)
                if not m:
                    continue
                cap = m.group(o["capture"]) if o.get("capture") else None
                return o["result"], m.group(0)[:300], cap
            return o["result"], f"HTTP {r.status_code}", None
        return None, "", None

    # -- one claim -------------------------------------------------------------------------------
    def file(self, row, today: date | None = None,
             on_before_submit: Callable[[], bool] | None = None) -> FileResult:
        today = today or date.today()
        ctx = claim_context(row, self.s.seller_central, today)
        ctx["description"] = self.flow.get("description", "")  # rendered after eligibility, see _run
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = self.s.audit_dir / row["order_id"] / f"{stamp}-{self.mode}"
        log: list[dict] = []
        try:
            try:
                return self._run(ctx, out, log, on_before_submit)
            except Expired as e:
                if self._relogged or log and any(x.get("sent_submit") for x in log):
                    raise Stop("NEEDS_LOGIN", str(e))
                self._relogged = True
                try:
                    self.relogin()
                except LoginFailed as lf:
                    raise Stop(lf.result, lf.message)
                log.append({"step": "relogin", "ok": True})
                return self._run(ctx, out / "after-relogin", log, on_before_submit)
        except Stop as e:
            return FileResult(e.result, e.message, e.claim_id, str(out), log)
        except Expired as e:
            return FileResult("NEEDS_LOGIN", str(e), None, str(out), log)
        except Exception as e:  # noqa: BLE001 - timeouts, proxy errors, surprises: a human's job
            return FileResult("NEEDS_HUMAN", f"{type(e).__name__}: {e}"[:400], None, str(out), log)
        finally:
            out.mkdir(parents=True, exist_ok=True)
            (out / "steps.json").write_text(json.dumps({"mode": self.mode, "steps": log}, indent=1, default=str))

    def _run(self, ctx: dict, out: Path, log: list, on_before_submit) -> FileResult:
        if self.mode == "live" and self.flow.get("_uncalibrated"):
            raise Stop("NEEDS_HUMAN", "http_flow.json is not calibrated against Seller Central yet; live filing is off")
        for n, step in enumerate(self.flow["steps"], start=1):
            entry = {"step": step["name"]}
            if step.get("submit"):
                if self.mode != "live":
                    req = render({k: step[k] for k in ("method", "url", "params", "json", "form") if k in step}, ctx)
                    self._audit(out, n, step["name"], "request-not-sent", req)
                # the same checks in dry_run and live, so a dry run shows what live would do
                if self.flow.get("single_line_only") and len(ctx.get("items") or []) > 1:
                    raise Stop("NEEDS_HUMAN", "more than one line on this order: Amazon takes one submit per "
                                              "item; file it by hand")
                left = sorted(set(_VAR.findall(json.dumps(render(
                    {k: step[k] for k in ("url", "params", "json", "form", "headers") if k in step}, ctx)))))
                if left:
                    raise Stop("NEEDS_HUMAN", f"submit request still has unfilled values: {', '.join(left)}")
                if self.mode != "live":
                    log.append({**entry, "skipped": "dry_run"})
                    return FileResult("DRY_RUN_OK", "read-only calls done; submit request written, not sent",
                                      None, str(out), log)
                if on_before_submit is not None and not on_before_submit():
                    raise Stop("NEEDS_HUMAN", "claim state changed before submit; not submitted")
                entry["sent_submit"] = True
                log.append(entry)
                try:
                    r = self._send(step, ctx, out, n)
                except Expired as e:
                    raise Stop("NEEDS_HUMAN", f"{e} after the submit request; check Manage SAFE-T claims")
                except Exception as e:  # noqa: BLE001
                    raise Stop("NEEDS_HUMAN", f"submit sent, answer unclear ({type(e).__name__}: {e}); "
                                              "check Manage SAFE-T claims")
            else:
                r = self._send(step, ctx, out, n)
                log.append(entry)
            entry["status"] = r.status_code
            res, text, cap = self._outcome(step, r, ctx)
            entry.update(result=res, text=text)
            if res == "FILED":
                return FileResult("FILED", text, cap, str(out), log)
            if res:
                raise Stop(res, text, cap)
            if step.get("expect_status") and r.status_code not in step["expect_status"]:
                raise Stop("NEEDS_HUMAN", f"step {step['name']}: HTTP {r.status_code}")
            if step.get("submit"):
                raise Stop("NEEDS_HUMAN", f"submit answered HTTP {r.status_code} without a known confirmation; "
                                          "check Manage SAFE-T claims")
            self._save(step, r, ctx)
            # the description is filled once Amazon's own item data is in; an empty value stays a
            # {placeholder}, which the submit guard refuses
            ctx["description"] = render(self.flow.get("description", ""),
                                        {k: v for k, v in ctx.items() if v not in (None, "")})
        return FileResult("NEEDS_HUMAN", "flow ended without a confirmation", None, str(out), log)
