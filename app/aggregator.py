"""汇总核算端：选择两站报送版 -> HTTP 区间计数 -> 出复核报告。

任一站统计失败都不生成报告。报告持久化在汇总端 SQLite，
站点再凭报告号回调 /api/reports/<no> 核验阈值与版本。
"""
from __future__ import annotations

import json
import os
import secrets
import urllib.error
import urllib.request
from datetime import datetime

from flask import (
    Flask, flash, jsonify, redirect, render_template, request, url_for,
)

from . import db
from .stats import (
    HttpStatsTransport, StationMeter, StatsError, format_threshold,
    run_calculation,
)


def _station_registry() -> list[dict]:
    """从环境变量装配两个站点。"""
    return [
        {
            "key": "station1",
            "code": os.environ.get("STATION1_CODE", "station1"),
            "name": os.environ.get("STATION1_NAME", "维修站一"),
            "url": os.environ.get("STATION1_URL", "http://127.0.0.1:5001"),
            "public_url": os.environ.get(
                "STATION1_PUBLIC_URL", "http://127.0.0.1:5001"
            ),
        },
        {
            "key": "station2",
            "code": os.environ.get("STATION2_CODE", "station2"),
            "name": os.environ.get("STATION2_NAME", "维修站二"),
            "url": os.environ.get("STATION2_URL", "http://127.0.0.1:5002"),
            "public_url": os.environ.get(
                "STATION2_PUBLIC_URL", "http://127.0.0.1:5002"
            ),
        },
    ]


def fetch_remote_versions(base_url: str, timeout: float = 5.0) -> dict:
    url = base_url.rstrip("/") + "/api/versions"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def create_app(db_path: str | None = None,
               stations: list[dict] | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-repair-threshold")
    app.config["DB_PATH"] = db_path or os.environ.get("AGG_DB_PATH") \
        or os.environ.get("DB_PATH", "data/aggregator.db")
    app.config["STATIONS"] = stations or _station_registry()
    db.init_agg_db(app.config["DB_PATH"])

    def station_by_code(code: str) -> dict | None:
        for s in app.config["STATIONS"]:
            if s["code"] == code or s["key"] == code:
                return s
        return None

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "role": "aggregator"})

    @app.get("/")
    def index():
        remote: dict[str, dict] = {}
        for s in app.config["STATIONS"]:
            info: dict = {"station": s, "data": None, "error": None}
            try:
                info["data"] = fetch_remote_versions(s["url"])
            except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
                info["error"] = str(exc)
            remote[s["key"]] = info
        reports = db.list_reports(app.config["DB_PATH"])
        return render_template("agg/index.html", remote=remote, reports=reports)

    def _input_value(*names: str) -> str:
        """依次从 JSON 请求体 / 表单 / 查询串中取第一个非空值。"""
        blob = request.get_json(silent=True)
        for n in names:
            if isinstance(blob, dict) and blob.get(n) not in (None, ""):
                return str(blob[n]).strip()
            v = (request.form.get(n) or request.args.get(n) or "").strip()
            if v:
                return v
        return ""

    V1_KEYS = ("station1_version", "version1", "v1", "s1_version",
               "station_a_version", "a_version", "station1")
    V2_KEYS = ("station2_version", "version2", "v2", "s2_version",
               "station_b_version", "b_version", "station2")

    @app.post("/calculate")
    def calculate():
        try:
            raw1 = _input_value(*V1_KEYS)
            raw2 = _input_value(*V2_KEYS)
            if not raw1 or not raw2:
                raise ValueError("请为两个站都选择/填写报送版号")
            try:
                v1, v2 = int(raw1), int(raw2)
            except ValueError as exc:
                raise ValueError(f"报送版号必须是整数：{raw1!r}/{raw2!r}") from exc
            if v1 <= 0 or v2 <= 0:
                raise ValueError("报送版号必须为正整数")
        except ValueError as exc:
            wants_json = request.is_json or (
                request.headers.get("Accept", "").startswith("application/json")
            )
            if wants_json:
                return jsonify({"ok": False, "error": str(exc)}), 400
            flash(f"核算未开始：{exc}", "calc_error")
            return redirect(url_for("index") + "#calculate")

        s1, s2 = app.config["STATIONS"][0], app.config["STATIONS"][1]
        meters = {
            s1["code"]: StationMeter(
                s1["code"], s1["name"], v1,
                HttpStatsTransport(s1["url"]),
            ),
            s2["code"]: StationMeter(
                s2["code"], s2["name"], v2,
                HttpStatsTransport(s2["url"]),
            ),
        }
        versions = {s1["code"]: v1, s2["code"]: v2}
        wants_json = request.is_json or (
            "application/json" in request.headers.get("Accept", "")
            and "text/html" not in request.headers.get("Accept", "")
        )

        try:
            result = run_calculation(meters, versions)
        except (StatsError, ValueError) as exc:
            # 任一站失败：不出报告
            if wants_json:
                return jsonify({"ok": False, "report_created": False,
                                "error": f"统计失败，本次不出报告：{exc}"}), 502
            flash(f"统计失败，本次不出报告。{exc}", "calc_error")
            return redirect(url_for("index") + "#calculate")
        except Exception as exc:  # 防御：任何意外都不能产出半截报告
            app.logger.exception("calculation failed")
            if wants_json:
                return jsonify({"ok": False, "report_created": False,
                                "error": f"核算异常，本次不出报告：{exc}"}), 500
            flash(f"核算异常，本次不出报告：{exc}", "calc_error")
            return redirect(url_for("index") + "#calculate")

        report_no = "R" + datetime.now().strftime("%Y%m%d-%H%M%S") \
            + "-" + secrets.token_hex(2).upper()
        usage = result.report_usage()
        report = {
            "report_no": report_no,
            "created_at": db.now_iso(),
            "n": result.n,
            "rank_q1": result.rank_q1,
            "rank_q3": result.rank_q3,
            "q1": result.q1,
            "q3": result.q3,
            "iqr": result.iqr,
            "threshold_num": result.threshold_num,
            "threshold_den": result.threshold_den,
            "threshold_real": result.threshold_real,
            "threshold_text": format_threshold(
                result.threshold_num, result.threshold_den),
            "s1_code": s1["code"], "s1_name": s1["name"], "s1_version": v1,
            "s2_code": s2["code"], "s2_name": s2["name"], "s2_version": v2,
            "usage": usage,
        }
        db.insert_report(app.config["DB_PATH"], report)
        if wants_json:
            payload = dict(report)
            payload["ok"] = True
            payload["api_url"] = url_for(
                "api_report", report_no=report_no, _external=False)
            return jsonify(payload), 201
        return redirect(url_for("report_page", report_no=report_no))

    def _report_or_404(report_no: str):
        report = db.get_report(app.config["DB_PATH"], report_no)
        if report is None:
            return None
        report["threshold_text"] = format_threshold(
            report["threshold_num"], report["threshold_den"])
        # 附加站点公开地址，供页面拼查询链接
        extras = {}
        for key, code_field, url_field in (
            ("station1", "s1_code", None),
            ("station2", "s2_code", None),
        ):
            s = station_by_code(report[code_field])
            extras[key + "_public_url"] = (s or {}).get("public_url", "")
        report.update(extras)
        return report

    @app.get("/reports/<report_no>")
    def report_page(report_no: str):
        report = _report_or_404(report_no)
        if report is None:
            return render_template("agg/not_found.html",
                                   report_no=report_no), 404
        return render_template("agg/report.html", r=report)

    # 兼容单数路径 /report/<no>
    @app.get("/report/<report_no>")
    def report_page_alias(report_no: str):
        return report_page(report_no)

    @app.get("/api/reports/<report_no>")
    def api_report(report_no: str):
        report = db.get_report(app.config["DB_PATH"], report_no)
        if report is None:
            return jsonify({"error": "report_not_found",
                            "message": f"报告 {report_no} 不存在"}), 404

        station_code = request.args.get("station")
        base = {
            "report_no": report["report_no"],
            "created_at": report["created_at"],
            "n": report["n"],
            "rank_q1": report["rank_q1"],
            "rank_q3": report["rank_q3"],
            "q1": report["q1"],
            "q3": report["q3"],
            "iqr": report["iqr"],
            "threshold_num": report["threshold_num"],
            "threshold_den": report["threshold_den"],
            "threshold_real": report["threshold_real"],
            "threshold_text": format_threshold(
                report["threshold_num"], report["threshold_den"]),
        }
        if station_code:
            if station_code == report["s1_code"]:
                base["station"] = {
                    "code": report["s1_code"], "name": report["s1_name"],
                    "version": report["s1_version"],
                }
            elif station_code == report["s2_code"]:
                base["station"] = {
                    "code": report["s2_code"], "name": report["s2_name"],
                    "version": report["s2_version"],
                }
            else:
                return jsonify({"error": "unknown_station",
                                "message": f"汇总端不认识站点 {station_code}"}), 400
        else:
            base["stations"] = {
                report["s1_code"]: {
                    "name": report["s1_name"], "version": report["s1_version"]
                },
                report["s2_code"]: {
                    "name": report["s2_name"], "version": report["s2_version"]
                },
            }
            base["usage"] = report["usage"]
        return jsonify(base)

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
