"""The flow engine against a fake SAFE-T page (not Amazon's real DOM: that is calibrated live)."""

import json
import os
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from safet.config import Settings
from safet.filer import Filer

PAGE = """<!doctype html><title>SAFE-T</title>
<h1>Manage SAFE-T claims</h1>
<label>Search <input id=q></label>
<table><tr><th>Order</th><th>Status</th></tr>%(rows)s</table>
<button onclick="document.getElementById('f').hidden=false">File a new claim</button>
<div id=f hidden>
 <label><input type=radio name=ft> Easy Ship / Self Ship / Seller Flex</label>
 <label>Order ID <input id=oid></label>
 <button onclick="chk()">Check eligibility</button>
 <div id=msg></div>
 <div id=g hidden>
  <label><input type=radio name=issue> I did not receive the return</label>
  <label><input type=radio name=reason> Item was refunded but not returned to me</label>
  <label>Quantity <input id=qty></label>
  <button onclick="sub()">Submit</button>
 </div>
</div>
<div id=done></div>
<script>
function chk(){var o=document.getElementById('oid').value;
 if(o.startsWith('999')){document.getElementById('msg').textContent='This order is not eligible for a SAFE-T claim.';return}
 document.getElementById('g').hidden=false}
function sub(){fetch('/submit',{method:'POST',body:document.getElementById('oid').value}).then(()=>{
 document.getElementById('done').textContent='Your claim has been submitted. Claim ID: 50598-11111-2222222'})}
</script>"""


class H(BaseHTTPRequestHandler):
    submitted: list = []
    existing: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/expired"):
            self.send_response(302)
            self.send_header("Location", "/ap/signin?x=1")
            self.end_headers()
            return
        rows = "".join(f"<tr><td>{o}</td><td>Under review</td></tr>" for o in H.existing)
        body = (PAGE % {"rows": rows}).encode() if not self.path.startswith("/ap/") else b"<h1>Sign in</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        H.submitted.append(self.rfile.read(n).decode())
        self.send_response(204)
        self.end_headers()


@pytest.fixture
def site():
    H.submitted, H.existing = [], []
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def s(tmp_path, site):
    # CI installs Playwright's own Chromium; some sandboxes ship one at /opt/pw-browsers instead
    if not os.environ.get("CHROMIUM_PATH") and os.path.exists("/opt/pw-browsers/chromium"):
        os.environ["CHROMIUM_PATH"] = "/opt/pw-browsers/chromium"
    st = Settings()
    st.data_dir, st.seller_central = tmp_path, site
    return st


def claim(oid="401-A"):
    return {"order_id": oid, "anchor": "2026-09-28", "lines_json": json.dumps([
        {"sku": "P10001558-6XL", "refund_at": "2026-09-28T10:00:00+00:00"}])}


def test_dry_run_walks_the_form_and_never_submits(s):
    with Filer(s, "dry_run") as f:
        r = f.file(claim(), date(2026, 12, 7))
    assert r.result == "DRY_RUN_OK", r.message
    assert H.submitted == []
    shots = sorted(os.listdir(r.audit_dir))
    assert any("dry-run-stop" in x for x in shots) and "steps.json" in shots


def test_live_files_and_reads_the_claim_id(s):
    calls = []
    with Filer(s, "live") as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: calls.append(1) or True)
    assert r.result == "FILED" and r.claim_id == "50598-11111-2222222", r.message
    assert H.submitted == ["401-A"] and calls == [1]


def test_live_refuses_when_state_moved(s):
    with Filer(s, "live") as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: False)
    assert r.result == "NEEDS_HUMAN" and H.submitted == []


def test_existing_claim_in_listing_is_not_refiled(s):
    H.existing = ["401-A"]
    with Filer(s, "live") as f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "ALREADY_FILED" and H.submitted == []


def test_ineligible(s):
    with Filer(s, "live") as f:
        r = f.file(claim("999-X"), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "INELIGIBLE" and "not eligible" in r.message and H.submitted == []


def test_expired_session_needs_login(s, monkeypatch):
    for k in ("SC_EMAIL", "SC_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    f = Filer(s, "live")
    f.flow = {**f.flow, "start_url": "{base}/expired"}
    with f:
        r = f.file(claim(), date(2026, 12, 7), on_before_submit=lambda: True)
    assert r.result == "NEEDS_LOGIN" and H.submitted == []
