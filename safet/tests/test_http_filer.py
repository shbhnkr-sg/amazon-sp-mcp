"""The HTTP filer against a fake SAFE-T API (not Amazon's real endpoints: those are captured live)."""

import json
import os
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from safet.config import Settings
from safet.http_filer import HttpFiler, json_path, render
from safet.session import (
    LoginFailed,
    NoProxy,
    import_cookies,
    load_session,
    save_session,
)

FLOW = {
    "signin_url_pattern": "/ap/signin",
    "steps": [
        {"name": "page", "method": "GET", "url": "{base}/safet-claims/listing", "expect_status": [200],
         "save": {"csrf": {"regex": "name=csrf content=\"([^\"]+)\""}}},
        {"name": "existing", "method": "GET", "url": "{base}/api/claims", "params": {"q": "{order_id}"},
         "headers": {"anti-csrftoken-a2z": "{csrf}"}, "expect_status": [200],
         "outcomes": [{"pattern": "{order_id}", "result": "ALREADY_FILED"}]},
        {"name": "eligibility", "method": "GET", "url": "{base}/api/eligibility", "params": {"orderId": "{order_id}"},
         "expect_status": [200], "save": {"token": {"json": "eligibility.token"}},
         "outcomes": [{"pattern": "not eligible", "result": "INELIGIBLE"}]},
        {"name": "submit", "method": "POST", "url": "{base}/api/claims", "submit": True,
         "headers": {"anti-csrftoken-a2z": "{csrf}"},
         "json": {"orderId": "{order_id}", "token": "{token}", "items": "{items}", "qty": "{qty}"},
         "outcomes": [{"pattern": "\"claimId\": \"([0-9-]+)\"", "result": "FILED", "capture": 1}]},
    ],
}


class H(BaseHTTPRequestHandler):
    submitted: list = []
    existing: list = []
    expired = False
    submit_status = 200

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def _signed_in(self):
        return "session-id=ok" in (self.headers.get("Cookie") or "") and not H.expired

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/ap/"):
            return self._send(200, "<h1>Sign in</h1>", "text/html")
        if not self._signed_in():
            return self._send(302, "", headers=[("Location", "/ap/signin?x=1")])
        if u.path == "/safet-claims/listing":
            return self._send(200, '<meta name=csrf content="tok123">', "text/html",
                              headers=[("Set-Cookie", "rotated=1; Path=/")])
        q = parse_qs(u.query)
        if u.path == "/api/claims":
            assert self.headers.get("anti-csrftoken-a2z") == "tok123"
            return self._send(200, json.dumps({"claims": [{"orderId": o} for o in H.existing if o == q["q"][0]]}))
        if u.path == "/api/eligibility":
            if q["orderId"][0].startswith("999"):
                return self._send(200, json.dumps({"message": "This order is not eligible for a SAFE-T claim."}))
            return self._send(200, json.dumps({"eligibility": {"token": "elig-1"}}))
        return self._send(404, "{}")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n).decode())
        H.submitted.append(body)
        if H.submit_status != 200:
            return self._send(H.submit_status, "{}")
        return self._send(200, json.dumps({"claimId": "50598-11111-2222222"}))


@pytest.fixture
def site():
    H.submitted, H.existing, H.expired, H.submit_status = [], [], False, 200
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def s(tmp_path, site):
    st = Settings()
    st.data_dir, st.seller_central, st.sc_proxy = tmp_path, site, "direct"
    host = urlparse(site).hostname
    save_session(st, [{"name": "session-id", "value": "ok", "domain": host, "path": "/"}], "test-ua", "test")
    return st


def claim(oid="401-A"):
    return {"order_id": oid, "anchor": "2026-09-28", "lines_json": json.dumps([
        {"sku": "P10001558-6XL", "order_item_id": "111", "refund_at": "2026-09-28T10:00:00+00:00"}])}


def no_login(_s):
    raise LoginFailed("NEEDS_LOGIN", "no credentials")


def test_render_keeps_raw_values_and_json_path():
    ctx = {"items": [{"sku": "A"}], "order_id": "1-2", "qty": 2}
    assert render({"a": "{items}", "b": "o={order_id}", "c": "{qty}", "d": "{nope}"}, ctx) == \
        {"a": [{"sku": "A"}], "b": "o=1-2", "c": 2, "d": "{nope}"}
    assert json_path({"a": {"b": [{"c": 5}]}}, "a.b[0].c") == 5 and json_path({}, "a.b") is None


def test_dry_run_sends_read_calls_and_never_submits(s):
    with HttpFiler(s, "dry_run", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7))
    assert r.result == "DRY_RUN_OK", r.message
    assert H.submitted == []
    files = sorted(os.listdir(r.audit_dir))
    assert "04-submit.request-not-sent.json" in files and "steps.json" in files
    req = json.loads(open(os.path.join(r.audit_dir, "04-submit.request-not-sent.json")).read())
    assert req["json"]["token"] == "elig-1" and req["json"]["items"][0]["order_item_id"] == "111"
    # tokens and cookies never reach the audit
    sent = json.loads(open(os.path.join(r.audit_dir, "02-existing.request.json")).read())
    assert sent["headers"]["anti-csrftoken-a2z"] == "***"
    # rotated cookies are kept for the next run
    assert "rotated" in {c["name"] for c in load_session(s)["cookies"]}


def test_live_files_and_reads_the_claim_id(s):
    calls = []
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: calls.append(1) or True)
    assert r.result == "FILED" and r.claim_id == "50598-11111-2222222", r.message
    assert [b["orderId"] for b in H.submitted] == ["401-A"] and calls == [1]


def test_live_refuses_when_state_moved(s):
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: False)
    assert r.result == "NEEDS_HUMAN" and H.submitted == []


def test_existing_claim_is_not_refiled(s):
    H.existing = ["401-A"]
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "ALREADY_FILED" and H.submitted == []


def test_ineligible(s):
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim("999-X"), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "INELIGIBLE" and "not eligible" in r.message and H.submitted == []


def test_unclear_submit_answer_is_never_retried(s):
    H.submit_status = 500
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_HUMAN" and len(H.submitted) == 1


def test_expired_session_without_credentials_needs_login(s):
    H.expired = True
    with HttpFiler(s, "live", FLOW, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_LOGIN" and H.submitted == []


def test_expired_session_relogs_once_then_files(s):
    H.expired = True
    logins = []

    def login(st):
        logins.append(1)
        H.expired = False
        return 1

    with HttpFiler(s, "live", FLOW, login=login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "FILED" and logins == [1] and len(H.submitted) == 1


def test_uncalibrated_flow_never_files_live(s):
    with HttpFiler(s, "live", {**FLOW, "_uncalibrated": True}, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_HUMAN" and H.submitted == []


def test_proxy_is_required(s):
    s.sc_proxy = ""
    with pytest.raises(NoProxy):
        HttpFiler(s, "live", FLOW, login=no_login).__enter__()


def test_proxy_is_used(s, monkeypatch):
    import httpx

    seen = {}
    real = httpx.Client

    def spy(*a, **kw):
        seen["proxy"] = kw.get("proxy")
        return real(*a, **{**kw, "proxy": None})

    monkeypatch.setattr(httpx, "Client", spy)
    s.sc_proxy = "http://100.112.109.66:8888"
    with HttpFiler(s, "dry_run", FLOW, login=no_login):
        pass
    assert seen["proxy"] == "http://100.112.109.66:8888"


def test_import_cookies_formats(s, tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps([{"name": "at-acbin", "value": "x", "domain": ".amazon.in", "path": "/"},
                             {"name": "other", "value": "y", "domain": ".example.com"}]))
    assert import_cookies(s, p) == 1
    t = tmp_path / "c.txt"
    t.write_text("# Netscape HTTP Cookie File\n#HttpOnly_.amazon.in\tTRUE\t/\tTRUE\t0\tsess-at-acbin\tz\n")
    assert import_cookies(s, t) == 1
    d = load_session(s)
    assert d["cookies"][0]["httpOnly"] and d["source"] == "import:c.txt"
    assert oct(os.stat(s.session_path).st_mode & 0o777) == "0o600"


def test_credentials_from_amazon_auto_review_secrets_file(tmp_path, monkeypatch):
    from safet.session import credentials

    for k in ("SC_EMAIL", "SC_PASSWORD", "SC_TOTP_SECRET"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / "secrets.json"
    f.write_text(json.dumps({"amazon_email": "e", "amazon_password": "p", "amazon_totp_secret": "t",
                             "twilio_auth_token": "unused"}))
    monkeypatch.setenv("SC_SECRETS_FILE", str(f))
    assert credentials() == {"email": "e", "password": "p", "totp": "t"}
    monkeypatch.setenv("SC_PASSWORD", "env-wins")
    assert credentials()["password"] == "env-wins"
    monkeypatch.setenv("SC_SECRETS_FILE", str(tmp_path))  # docker makes a directory for a missing file
    monkeypatch.delenv("SC_PASSWORD")
    assert credentials() == {"email": "", "password": "", "totp": ""}


def test_saved_cookies_load_into_chromium(tmp_path):
    """Playwright's own Chromium accepts every saved cookie, __Host- ones included."""
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright
    from safet.session import pw_cookies

    saved = [{"name": "__Host-ngs", "value": "a", "domain": "sellercentral.amazon.in", "path": "/",
              "expires": 2000000000, "secure": True, "httpOnly": True, "sameSite": "Lax"},
             {"name": "session-id", "value": "b", "domain": ".amazon.in", "path": "/", "expires": -1},
             {"name": "__Secure-x", "value": "c", "domain": ".amazon.in", "path": "/", "secure": False}]
    exe = os.environ.get("CHROMIUM_PATH") or ("/opt/pw-browsers/chromium" if os.path.exists(
        "/opt/pw-browsers/chromium") else None)
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=exe)
            ctx = b.new_context()
            ctx.add_cookies(pw_cookies(saved))
            names = {c["name"] for c in ctx.cookies("https://sellercentral.amazon.in/")}
            b.close()
    except Exception as e:  # noqa: BLE001
        if "Executable doesn't exist" in str(e):
            pytest.skip("no Chromium installed")
        raise
    assert names == {"__Host-ngs", "session-id", "__Secure-x"}


def test_find_picks_one_value():
    from safet.http_filer import find

    elig = {"eligibleSystemStoredIdList": [
        {"systemStoredEntityId": "sse-1", "additionalData": json.dumps({"orderItemId": "111", "sku": "A-1"})},
        {"systemStoredEntityId": "sse-2", "additionalData": json.dumps({"orderItemId": "222", "sku": "B-2"})}]}
    spec = {"in": "eligibleSystemStoredIdList", "take": "systemStoredEntityId", "match": "{order_item_id}",
            "single_ok": True}
    assert find(elig, spec, {"order_item_id": "222"}) == "sse-2"
    assert find(elig, spec, {"order_item_id": "999"}) is None  # two candidates, no match: stop
    one = {"eligibleSystemStoredIdList": [{"systemStoredEntityId": "sse-9"}]}
    assert find(one, spec, {"order_item_id": "999"}) == "sse-9"
    meta = {"reasons": [{"reasonCode": "R1", "reasonDescription": "Item was damaged",
                         "subReasons": [{"subReasonCode": "S9", "subReasonDescription": "x"}]},
                        {"reasonCode": "R2", "reasonDescription": "I did not receive the return",
                         "subReasons": [{"subReasonCode": "S1", "subReasonDescription":
                                         "Item was refunded but not returned to me"}]}]}
    assert find(meta, {"take": "reasonCode", "match": "did not receive the return"}, {}) == "R2"
    assert find(meta, {"take": "subReasonCode", "match": "refunded but not returned"}, {}) == "S1"


def test_submit_with_unfilled_values_is_never_sent(s):
    flow = json.loads(json.dumps(FLOW))
    flow["steps"][3]["json"]["reason"] = "{reason}"
    with HttpFiler(s, "live", flow, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_HUMAN" and "reason" in r.message and H.submitted == []


def test_multi_line_order_is_left_to_a_person(s):
    row = claim()
    row["lines_json"] = json.dumps([{"sku": "A", "order_item_id": "1", "refund_at": "2026-09-28T10:00:00+00:00"},
                                    {"sku": "B", "order_item_id": "2", "refund_at": "2026-09-28T10:00:00+00:00"}])
    with HttpFiler(s, "live", {**FLOW, "single_line_only": True}, login=no_login) as f:
        r = f.file(row, date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_HUMAN" and H.submitted == []


ELIG_408 = {
    "subscription": True, "claimType": "SAFET", "marketplaceId": "44571", "program": "program-sellerFlex",
    "requesterList": [{"requesterId": "15506321325"}], "inEligibleSystemStoredIdList": [],
    "eligibleSystemStoredIdList": [{
        "eligibilityCode": "RETURN_NOT_DELIVERED_TEST", "systemStoredEntityId": "67678332628242:",
        "additionalData": {"orderItemId": "67678332628242", "asin": "B0DPB2W4YY", "quantity": "1"},
        "systemStoredEntityName": "Indietoga Maxi Dress (P10001558_ Blue_6XL)", "originalQuantity": 1}],
    "eligibilityMetadata": {"reasonCodes": [
        {"reasonCode": "ADMGD", "reasonDescription": "I received damaged/ used item",
         "subReasonCodes": [{"subReasonCode": "ADMGD-a", "subReasonDescription": "Product heavily damaged"}]},
        {"reasonCode": "RNOTR", "reasonDescription": "I did not receive the return",
         "subReasonCodes": [{"subReasonCode": "RNOTR-a", "subReasonDescription": "Item was refunded but not returned to me"},
                            {"subReasonCode": "RNOTR-d", "subReasonDescription": "Dispute return delivery status"}]}]}}


class FakeResp:
    def __init__(self, body):
        self.text, self._b, self.status_code, self.cookies = json.dumps(body), body, 200, {}

    def json(self):
        return self._b


def _shipped(table):
    from safet.http_filer import load_flow

    flow = load_flow(Settings().flow_path)
    flow["steps"][0]["save"]["subreason"]["map"]["table"] = table
    return flow


def test_shipped_flow_reads_amazons_eligibility_answer(s):
    flow = _shipped({"RETURN_NOT_DELIVERED_TEST": "RNOTR-a"})
    f = HttpFiler(s, "dry_run", flow, login=no_login)
    ctx = {"order_item_id": "999", "sku_rx": "$^"}
    f._save(flow["steps"][0], FakeResp(ELIG_408), ctx)
    assert ctx["sse_id"] == "67678332628242:" and ctx["subreason"] == "RNOTR-a"
    assert ctx["reason"] == "RNOTR" and ctx["reason_desc"] == "I did not receive the return"
    assert ctx["subreason_desc"] == "Item was refunded but not returned to me"
    assert ctx["title"].startswith("Indietoga")


def test_eligibility_code_without_a_rule_stops(s):
    from safet.http_filer import Stop

    flow = _shipped({"RETURN_NOT_DELIVERED_TEST": "HOLD"})
    f = HttpFiler(s, "dry_run", flow, login=no_login)
    with pytest.raises(Stop) as e:
        f._save(flow["steps"][0], FakeResp(ELIG_408), {"order_item_id": "1", "sku_rx": "$^"})
    assert e.value.result == "NEEDS_HUMAN" and "RETURN_NOT_DELIVERED_TEST" in e.value.message


def test_claim_already_exists_reads_the_claim_id():
    from safet.http_filer import HttpFiler as F
    from safet.http_filer import load_flow

    step = load_flow(Settings().flow_path)["steps"][0]
    body = {"inEligibleSystemStoredIdList": [{"inEligibilityCode": "CLAIM_ALREADY_EXISTS",
                                              "claimId": "48271-31505-1599739", "claimStatus": "NOGRNT"}],
            "eligibleSystemStoredIdList": []}
    assert F._outcome(step, FakeResp(body), {"order_id": "407"})[0::2] == ("ALREADY_FILED", "48271-31505-1599739")


def test_empty_description_values_block_submit(s):
    flow = json.loads(json.dumps(FLOW))
    flow["description"] = "refunded on {refund_date} for {order_id}"
    flow["steps"][3]["json"]["description"] = "{description}"
    row = claim()
    row["anchor"] = None
    row["lines_json"] = json.dumps([{"sku": "A", "order_item_id": "1"}])  # no refund date known
    with HttpFiler(s, "live", flow, login=no_login) as f:
        r = f.file(row, date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_HUMAN" and "refund_date" in r.message and H.submitted == []


def test_shipped_flow_matches_the_bundle_contract():
    from safet.http_filer import load_flow

    flow = load_flow(Settings().flow_path)
    urls = [st["url"] for st in flow["steps"]]
    assert urls == ["{base}/safet-claims/disputemanagement/eligibility",
                    "{base}/safet-claims/disputemanagement/submit"]
    sub = flow["steps"][-1]
    assert sub["submit"] and sub["json"]["clientName"] == "SAFET" and sub["json"]["entityType"] == "orderId"


def test_dry_run_reports_what_live_would_refuse(s):
    flow = json.loads(json.dumps(FLOW))
    flow["steps"][3]["json"]["reason"] = "{reason}"
    with HttpFiler(s, "dry_run", flow, login=no_login) as f:
        r = f.file(claim(), date(2026, 12, 7))
    assert r.result == "NEEDS_HUMAN" and "reason" in r.message and H.submitted == []
    assert "04-submit.request-not-sent.json" in os.listdir(r.audit_dir)
