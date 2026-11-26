"""pytest 可收集的快速回归：解析、算法对拍、站点 HTTP 层、汇总核算（假传输）。

直接运行：pytest -q tests/test_system.py
（没有 pytest 时，可用同目录 check_units.py 与 e2e_run.py 做完整核对。）
"""
from __future__ import annotations

import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.aggregator import create_app as create_agg  # noqa: E402
from app.csv_import import parse_csv_bytes  # noqa: E402
from app.station import create_app as create_station  # noqa: E402
from app.stats import StationMeter, run_calculation  # noqa: E402


# --------------------------------------------------------------- CSV 校验
@pytest.mark.parametrize("text,ok", [
    ("A,1\nB,2\n", True),
    ("工单号,分钟\nA,0\nB,65535\n", True),
    ("A,-1\n", False),
    ("A,65536\n", False),
    ("A,1.0\n", False),
    ("A,x\n", False),
    ("A,1\nA,2\n", False),
    ("A,1,9\n", False),
    ("只有表头\n", False),
])
def test_csv_validation(text, ok):
    res = parse_csv_bytes(text.encode("utf-8"))
    assert res.ok is ok, res.errors


def test_empty_bytes_rejected():
    assert parse_csv_bytes(b"").ok is False


# --------------------------------------------------------------- 算法对拍
class _LocalTransport:
    def __init__(self, path):
        self.path = path

    def fetch_stats(self, version, intervals):
        total, counts = db.interval_counts(self.path, version, intervals)
        return {"version": version, "total": total, "counts": counts}


def _naive(v1, v2):
    s = sorted(v1 + v2)
    n = len(s)
    q1 = s[(n + 3) // 4 - 1]
    q3 = s[(3 * n + 3) // 4 - 1]
    return n, q1, q3, 5 * q3 - 3 * q1


def test_quantiles_random_oracle(tmp_path):
    rnd = random.Random(4242)
    for i in range(60):
        p1 = str(tmp_path / f"a{i}.db")
        p2 = str(tmp_path / f"b{i}.db")
        db.init_station_db(p1)
        db.init_station_db(p2)
        vals1 = [rnd.randint(0, 65535) for _ in range(rnd.randint(1, 80))]
        vals2 = [rnd.randint(0, 65535) for _ in range(rnd.randint(1, 80))]
        ver1 = db.create_version(p1, [(f"A{j}", m) for j, m in enumerate(vals1)], "a")
        ver2 = db.create_version(p2, [(f"B{j}", m) for j, m in enumerate(vals2)], "b")
        meters = {
            "s1": StationMeter("s1", "1", ver1, _LocalTransport(p1)),
            "s2": StationMeter("s2", "2", ver2, _LocalTransport(p2)),
        }
        res = run_calculation(meters, {"s1": ver1, "s2": ver2})
        assert (res.n, res.q1, res.q3, res.threshold_num) == _naive(vals1, vals2)
        for u in res.usage:
            assert u["http_requests"] <= 33
            assert u["count_items"] <= 768


# --------------------------------------------------------------- 站点接口
@pytest.fixture()
def station_client(tmp_path):
    app = create_station(
        db_path=str(tmp_path / "s.db"), code="station1", name="测试一站",
        aggregator_url="http://aggregator",
    )
    return app.test_client()


def _upload(client, content: bytes, field="csv_file", name="x.csv"):
    from io import BytesIO
    return client.post(
        "/upload",
        data={field: (BytesIO(content), name)},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_station_upload_stats_and_orders(station_client):
    resp = _upload(station_client, "WO1,10\nWO2,60000\n".encode())
    assert resp.status_code == 200
    v = station_client.get("/api/versions").get_json()
    assert v["current_version"] == 1 and v["versions"][0]["row_count"] == 2

    stats = station_client.get("/api/stats?version=1&r=0-100").get_json()
    assert stats["total"] == 2 and stats["counts"] == [1]

    orders = station_client.get("/api/orders").get_json()
    assert [o["work_order"] for o in orders["orders"]] == ["WO1", "WO2"]


def test_station_reject_keeps_previous_version(station_client):
    _upload(station_client, "WO1,10\n".encode())
    bad = _upload(station_client, "WO2,99999\n".encode())
    assert "65535" in bad.text
    v = station_client.get("/api/versions").get_json()
    assert v["current_version"] == 1
    assert v["versions"][0]["row_count"] == 1


def test_api_upload_json_errors(station_client):
    r = station_client.post("/api/upload", data=b"", content_type="text/csv")
    assert r.status_code == 400
    r = station_client.post("/api/upload", data=b"A,bad\n",
                            content_type="text/csv")
    assert r.status_code == 422


# ------------------------------------------------- 汇总核算（假 HTTP 传输）
class _FakeHttp:
    paths: dict[str, str] = {}
    fail_urls: set[str] = set()

    def __init__(self, base_url, timeout=15):
        self.base_url = base_url

    def fetch_stats(self, version, intervals):
        if self.base_url in self.fail_urls:
            raise __import__("app.stats", fromlist=["StatsError"]).StatsError(
                "x", "simulated station down")
        total, counts = db.interval_counts(self.paths[self.base_url], version, intervals)
        return {"version": version, "total": total, "counts": counts}


@pytest.fixture()
def agg_env(tmp_path, monkeypatch):
    p1 = str(tmp_path / "s1.db")
    p2 = str(tmp_path / "s2.db")
    db.init_station_db(p1)
    db.init_station_db(p2)
    v1 = db.create_version(p1, [("A1", 1), ("A2", 50), ("A3", 900)], "a")
    v2 = db.create_version(p2, [("B1", 2), ("B2", 60), ("B3", 1000)], "b")
    _FakeHttp.paths = {"http://s1": p1, "http://s2": p2}
    _FakeHttp.fail_urls = set()

    import app.aggregator as aggmod
    monkeypatch.setattr(aggmod, "HttpStatsTransport", _FakeHttp)

    app = create_agg(
        db_path=str(tmp_path / "agg.db"),
        stations=[
            {"key": "station1", "code": "station1", "name": "一站",
             "url": "http://s1", "public_url": "http://localhost:5001"},
            {"key": "station2", "code": "station2", "name": "二站",
             "url": "http://s2", "public_url": "http://localhost:5002"},
        ],
    )
    return app.test_client(), v1, v2, tmp_path


def test_agg_calculate_success_and_report(agg_env):
    client, v1, v2, _ = agg_env
    r = client.post("/calculate",
                    json={"station1_version": v1, "station2_version": v2},
                    headers={"Accept": "application/json"})
    assert r.status_code == 201, r.get_data(as_text=True)
    data = r.get_json()
    # 合并排序 [1,2,50,60,900,1000], n=6, r1=ceil1.5=2 -> 2, r3=ceil4.5=5 -> 900
    assert (data["n"], data["q1"], data["q3"]) == (6, 2, 900)
    assert data["threshold_num"] == 5 * 900 - 3 * 2
    for u in data["usage"]["stations"]:
        assert u["http_requests"] <= 33 and u["count_items"] <= 768

    no = data["report_no"]
    page = client.get(f"/reports/{no}")
    assert page.status_code == 200 and no.encode() in page.data
    js = client.get(f"/api/reports/{no}?station=station1").get_json()
    assert js["station"]["version"] == v1


def test_agg_station_failure_no_report(agg_env):
    client, v1, v2, tmp = agg_env
    _FakeHttp.fail_urls.add("http://s2")
    r = client.post("/calculate",
                    data={"station1_version": str(v1),
                          "station2_version": str(v2)},
                    follow_redirects=False)
    assert r.status_code == 302 and r.headers["Location"].endswith("#calculate")
    import sqlite3
    count = sqlite3.connect(str(tmp / "agg.db")).execute(
        "SELECT COUNT(*) FROM reports").fetchone()[0]
    assert count == 0


def test_agg_unknown_report_404(agg_env):
    client, _, _, _ = agg_env
    assert client.get("/api/reports/NOPE").status_code == 404
    assert client.get("/reports/NOPE").status_code == 404
