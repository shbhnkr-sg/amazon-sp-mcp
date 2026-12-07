"""Approval page. LAN-only, token-guarded (APPROVAL_TOKEN). Every click is an event row."""

from __future__ import annotations

import html
import json
import secrets
from datetime import date

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
)
from starlette.routing import Route

from . import cycle
from .config import Settings
from .store import Store

CSS = """body{font:14px system-ui;margin:24px;max-width:1200px}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ddd;padding:6px;text-align:left;vertical-align:top}
.urgent{color:#b00;font-weight:600}button{padding:4px 10px;margin-right:4px}small{color:#666}"""


def make_app(s: Settings) -> Starlette:
    def store() -> Store:
        return Store(s.db_path)

    def authed(req: Request) -> bool:
        tok = req.query_params.get("t") or req.cookies.get("safet_t") or ""
        return bool(s.approval_token) and secrets.compare_digest(tok, s.approval_token)

    def actor(req: Request) -> str:
        return f"web:{req.client.host if req.client else '?'}"

    def page(body: str, req: Request) -> HTMLResponse:
        r = HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width'><title>SAFE-T</title>"
                         f"<style>{CSS}</style>{body}")
        if req.query_params.get("t"):
            r.set_cookie("safet_t", req.query_params["t"], httponly=True, samesite="strict", max_age=30 * 86400)
        return r

    async def index(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden: open the link from the digest", 403)
        st = store()
        today = cycle.today_ist()
        rows = st.all()
        def fmt(r):
            left = (date.fromisoformat(r["last_try"]) - today).days if r["last_try"] else ""
            cls = " class=urgent" if isinstance(left, int) and left <= 1 and r["state"] == "PENDING_APPROVAL" else ""
            acts = ""
            if r["state"] in ("PENDING_APPROVAL", "NEEDS_HUMAN"):
                acts = (f"<form method=post action='/approve/{r['order_id']}' style=display:inline>"
                        f"<button>Approve</button></form>")
            if r["state"] in ("WATCHING", "DUE", "PENDING_APPROVAL", "APPROVED", "NEEDS_HUMAN"):
                acts += (f"<form method=post action='/reject/{r['order_id']}' style=display:inline>"
                         f"<button>Don't file</button></form>")
            return (f"<tr{cls}><td><a href='/claim/{r['order_id']}'>{r['order_id']}</a></td><td>{r['state']}</td>"
                    f"<td>{html.escape(r['sub_channel'] or '')}</td><td>{float(r['value_inr'] or 0):,.0f}</td>"
                    f"<td>{r['gate'] or ''}<br><small>{html.escape(r['gate_reason'] or '')}</small></td>"
                    f"<td>{r['file_on'] or ''}<br><small>last {r['last_try'] or ''} ({left} d)</small></td>"
                    f"<td>{html.escape(r['claim_id'] or '')} {html.escape(r['flags'] or '')}"
                    f"<br><small>{html.escape((r['last_error'] or '')[:120])}</small></td><td>{acts}</td></tr>")
        order = {"PENDING_APPROVAL": 0, "NEEDS_HUMAN": 1, "APPROVED": 2, "DUE": 3, "FILING": 4, "WATCHING": 5}
        rows = sorted(rows, key=lambda r: (order.get(r["state"], 9), r["file_on"] or ""))
        show_all = req.query_params.get("all")
        if not show_all:
            rows = [r for r in rows if r["state"] in order or r["state"] == "FILED"]
        pend = sum(1 for r in rows if r["state"] == "PENDING_APPROVAL")
        bulk = ("<form method=post action='/approve-all'><button>Approve all clean claims waiting "
                f"({pend})</button></form>") if pend else ""
        body = (f"<h2>SAFE-T claims</h2><p>Mode: filer <b>{s.filer_mode}</b>, approval <b>{s.approval_mode}</b>. "
                f"<a href='/?all=1'>show all</a></p>{bulk}<table><tr><th>Order</th><th>State</th><th>Channel</th>"
                f"<th>Rs</th><th>Gate</th><th>File on</th><th>Claim / flags</th><th></th></tr>"
                + "".join(fmt(r) for r in rows) + "</table>")
        return page(body, req)

    async def claim(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden", 403)
        oid = req.path_params["oid"]
        st = store()
        r = st.get(oid)
        if r is None:
            return PlainTextResponse("not found", 404)
        ev = "".join(f"<tr><td>{e['ts']}</td><td>{e['actor']}</td><td>{e['kind']}</td>"
                     f"<td>{e['from_state'] or ''} → {e['to_state'] or ''}</td>"
                     f"<td><small>{html.escape(e['detail'] or '')[:400]}</small></td></tr>" for e in st.events(oid))
        shots = sorted((s.audit_dir / oid).glob("*/*.json")) if (s.audit_dir / oid).exists() else []
        imgs = "".join(f"<li><a href='/audit/{oid}/{p.parent.name}/{p.name}'>{p.parent.name}/{p.name}</a></li>"
                       for p in shots)
        lines = html.escape(json.dumps(json.loads(r["lines_json"] or "[]"), indent=1))
        body = (f"<p><a href='/'>← back</a></p><h2>{oid}: {r['state']}</h2><pre>{lines}</pre>"
                f"<h3>Audit trail</h3><table>{ev}</table><h3>Requests and answers</h3><ul>{imgs}</ul>")
        return page(body, req)

    async def audit_file(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden", 403)
        p = (s.audit_dir / req.path_params["oid"] / req.path_params["run"] / req.path_params["name"]).resolve()
        if not str(p).startswith(str(s.audit_dir.resolve())) or not p.is_file():
            return PlainTextResponse("not found", 404)
        return FileResponse(p)

    async def do_approve(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden", 403)
        cycle.approve(store(), req.path_params["oid"], actor(req))
        return RedirectResponse("/", 303)

    async def do_reject(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden", 403)
        cycle.reject(store(), req.path_params["oid"], actor(req), "rejected on the approval page")
        return RedirectResponse("/", 303)

    async def approve_all(req: Request):
        if not authed(req):
            return PlainTextResponse("forbidden", 403)
        st = store()
        for r in st.by_state("PENDING_APPROVAL"):
            if r["gate"] == "CLAIM":
                cycle.approve(st, r["order_id"], actor(req) + " (bulk)")
        return RedirectResponse("/", 303)

    async def health(_req: Request):
        return PlainTextResponse("OK")

    return Starlette(routes=[
        Route("/", index), Route("/health", health), Route("/claim/{oid}", claim),
        Route("/audit/{oid}/{run}/{name}", audit_file),
        Route("/approve/{oid}", do_approve, methods=["POST"]), Route("/reject/{oid}", do_reject, methods=["POST"]),
        Route("/approve-all", approve_all, methods=["POST"]),
    ])
