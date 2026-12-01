"""Dashboard data-table endpoints: pagination is validated and database errors are not echoed back.

limit must be 1–500 and offset 0–INT64 max; anything out of range or non-integer is a 400
invalid_pagination. LIMIT/OFFSET are bound as parameters, a failed query returns only a stable error
code (the details go to the server log), and the connection is closed on the failure paths too.
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard" / "server"))
import app  # noqa: E402

LEAK_MARKERS = ("Conversion Error", "SELECT", "INT64", "INT128", "duckdb", "LINE 1", "Traceback")


@pytest.fixture()
def study(tmp_path):
    d = tmp_path / "demo_study"
    (d / "trajectory").mkdir(parents=True)
    (d / "study.yaml").write_text("study_id: demo_study\n")
    con = duckdb.connect(str(d / "trajectory" / "study.duckdb"))
    con.execute("CREATE TABLE metrics(step INTEGER, v DOUBLE)")
    con.execute("INSERT INTO metrics SELECT i, i * 0.5 FROM range(120) t(i)")
    con.close()
    return d


def _no_leak(obj) -> None:
    text = json.dumps(obj)
    for m in LEAK_MARKERS:
        assert m not in text, m


def test_valid_pages_unchanged(study):
    r = app.data_table_rows(study, "metrics", 50, 0)
    assert r["total"] == 120 and len(r["rows"]) == 50 and r["rows"][0][0] == 0
    r = app.data_table_rows(study, "metrics", 50, 100)
    assert len(r["rows"]) == 20 and r["rows"][0][0] == 100
    assert app.data_table_rows(study, "metrics", 500, app.OFFSET_MAX)["rows"] == []   # the maximum itself is valid


@pytest.mark.parametrize("limit,offset", [
    (1, 999999999999999999999), (1, -1), (0, 0), (501, 0), (-5, 0), (1, 2**63), (True, 0), (1, 1.5),
])
def test_bad_pagination_rejected(study, limit, offset):
    r = app.data_table_rows(study, "metrics", limit, offset)
    assert r.get("code") == "invalid_pagination"
    _no_leak(r)


@pytest.mark.parametrize("name", ["nope", 'metrics" --', "1abc", "", "a" * 65])
def test_unknown_or_bad_table(study, name):
    r = app.data_table_rows(study, name, 10, 0)
    assert r.get("code") == "bad_table"
    _no_leak(r)


def test_query_failure_is_generic(study, capsys):
    (study / "trajectory" / "study.duckdb").write_bytes(b"not a duckdb file at all" * 100)
    for r in (app.data_table_rows(study, "metrics", 10, 0), app.data_tables(study)):
        assert r.get("code") == "data_query_failed"
        _no_leak(r)
    assert app.data_table_csv(study, "metrics") is None
    assert "failed" in capsys.readouterr().err          # the details go to the server log


def test_csv_still_works(study):
    b = app.data_table_csv(study, "metrics")
    assert b and b.decode("utf-8-sig").splitlines()[0] == "step,v"
    assert app.data_table_csv(study, "missing") is None


# ---- HTTP layer: out-of-range / non-integer parameters get a 400 whose body carries no error details ----

@pytest.fixture()
def server(study, monkeypatch):
    monkeypatch.setattr(app, "STUDIES_ROOT", study.parent)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.parametrize("q", [
    "limit=1&offset=999999999999999999999", "limit=abc&offset=0", "limit=1&offset=-1", "limit=1000&offset=0",
])
def test_http_bad_params_400(server, q):
    code, body = _get(f"{server}/api/study/demo_study/data/table/metrics?{q}")
    assert code == 400 and body["code"] == "invalid_pagination"
    _no_leak(body)


def test_http_bad_table_400(server):
    code, body = _get(f"{server}/api/study/demo_study/data/table/nope?limit=5")
    assert code == 400 and body["code"] == "bad_table"


def test_http_valid(server):
    code, body = _get(f"{server}/api/study/demo_study/data/table/metrics?limit=5&offset=10")
    assert code == 200 and len(body["rows"]) == 5 and body["rows"][0][0] == 10
    code, body = _get(f"{server}/api/study/demo_study/data/table/metrics")       # defaults are still 50/0
    assert code == 200 and len(body["rows"]) == 50
