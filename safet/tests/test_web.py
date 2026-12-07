import json

from starlette.testclient import TestClient

from safet.config import Settings
from safet.store import Store
from safet.web import make_app


def test_approval_page(tmp_path):
    s = Settings()
    s.data_dir, s.approval_token = tmp_path, "tok"
    st = Store(s.db_path)
    st.db.execute("insert into claims (order_id, state, gate, value_inr, file_on, last_try, lines_json) "
                  "values ('401-A','PENDING_APPROVAL','CLAIM',945,'2026-12-07','2026-12-10',?)", (json.dumps([]),))
    c = TestClient(make_app(s))
    assert c.get("/").status_code == 403
    assert c.get("/?t=wrong").status_code == 403
    r = c.get("/?t=tok")
    assert r.status_code == 200 and "401-A" in r.text
    assert c.post("/approve/401-A").status_code in (200, 303)  # cookie carries the token
    row = st.get("401-A")
    assert row["state"] == "APPROVED" and row["approved_by"].startswith("web:")
    assert c.get("/claim/401-A").status_code == 200
    assert c.get("/audit/401-A/x/../../safet.sqlite3").status_code == 404
