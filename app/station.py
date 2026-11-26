"""维修站独立应用：CSV 整表换版上传、版本/区间计数 API、凭报告号查超长工单。"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import (
    Flask, flash, jsonify, redirect, render_template, request, url_for,
)

from . import db
from .csv_import import parse_csv_bytes
from .stats import format_threshold


def create_app(db_path: str | None = None,
               code: str | None = None,
               name: str | None = None,
               aggregator_url: str | None = None,
               public_base_url: str | None = None,
               stats_delay_ms: int | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-repair-threshold")

    app.config["STATION_CODE"] = code or os.environ.get("STATION_CODE", "station1")
    app.config["STATION_NAME"] = name or os.environ.get("STATION_NAME", "维修站一")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "DB_PATH", f"data/{app.config['STATION_CODE']}.db"
    )
    app.config["AGGREGATOR_URL"] = (
        aggregator_url or os.environ.get("AGGREGATOR_URL", "http://127.0.0.1:5000")
    ).rstrip("/")
    # 供浏览器跳转的汇总端地址（容器内 AGGREGATOR_URL 的 docker 域名浏览器解析不了）
    app.config["AGGREGATOR_PUBLIC_URL"] = os.environ.get(
        "AGGREGATOR_PUBLIC_URL", "http://localhost:5000"
    ).rstrip("/")
    app.config["PUBLIC_BASE_URL"] = (
        public_base_url or os.environ.get("PUBLIC_BASE_URL", "")
    ).rstrip("/")
    if stats_delay_ms is None:
        stats_delay_ms = int(os.environ.get("STATS_DELAY_MS", "0") or "0")
    app.config["STATS_DELAY_MS"] = stats_delay_ms

    db.init_station_db(app.config["DB_PATH"])

    def fetch_aggregator_report(report_no: str) -> tuple[str, dict | None, str | None]:
        """返回 (state, payload, error)。

        state: ok / not_found / upstream_error / bad_request
        """
        q = urllib.parse.urlencode({"station": app.config["STATION_CODE"]})
        url = (
            f"{app.config['AGGREGATOR_URL']}/api/reports/"
            f"{urllib.parse.quote(report_no, safe='')}?{q}"
        )
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            return "ok", payload, None
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "not_found", None, "汇总端查无此报告号，请核对后重试。"
            try:
                data = json.loads(exc.read().decode("utf-8", "replace"))
                msg = data.get("error") or data.get("message") or f"HTTP {exc.code}"
            except Exception:
                msg = f"汇总端返回 HTTP {exc.code}"
            return "upstream_error", None, f"汇总端暂时无法核验报告：{msg}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return "upstream_error", None, f"无法连接汇总端核验报告：{exc}"

    def evaluate_report(report_no: str) -> dict:
        """供页面与 JSON API 共用的报告核验 + 本站工单查询逻辑。"""
        state, payload, error = fetch_aggregator_report(report_no)
        result: dict = {"report_no": report_no, "state": state, "error": error}
        if state != "ok" or payload is None:
            return result

        station_info = payload.get("station") or {}
        wanted_version = station_info.get("version")
        current = db.current_version(app.config["DB_PATH"])
        result.update({
            "wanted_version": wanted_version,
            "current_version": current,
            "threshold_real": payload.get("threshold_real"),
            "threshold_num": payload.get("threshold_num"),
            "threshold_den": payload.get("threshold_den", 2),
            "threshold_text": format_threshold(
                int(payload["threshold_num"]),
                int(payload.get("threshold_den", 2)),
            ) if payload.get("threshold_num") is not None else None,
            "report_created_at": payload.get("created_at"),
        })

        if current is None or current != wanted_version:
            result["state"] = "version_mismatch"
            return result

        rows = db.flagged_orders(
            app.config["DB_PATH"],
            current,
            int(payload["threshold_num"]),
            int(payload.get("threshold_den", 2)),
        )
        result["state"] = "ok"
        result["orders"] = [
            {"work_order": r["work_order"], "minutes": r["minutes"]} for r in rows
        ]
        result["version"] = current
        return result

    @app.get("/healthz")
    def healthz():
        return jsonify({
            "ok": True,
            "role": "station",
            "code": app.config["STATION_CODE"],
            "current_version": db.current_version(app.config["DB_PATH"]),
        })

    @app.get("/")
    def index():
        versions = db.list_versions(app.config["DB_PATH"])
        current = versions[0]["id"] if versions else None
        report_no = (request.args.get("report_no") or "").strip()
        query = evaluate_report(report_no) if report_no else None
        return render_template(
            "station/index.html",
            versions=versions,
            current=current,
            query=query,
        )

    @app.get("/report")
    def report_alias():
        report_no = (request.args.get("report_no") or "").strip()
        if not report_no:
            return redirect(url_for("index") + "#query")
        return redirect(url_for("index", report_no=report_no) + "#query")

    def _extract_upload() -> tuple[bytes, str]:
        """兼容不同表单字段名；也支持直接把 CSV 作为原始请求体。"""
        upload_file = None
        for field in ("csv_file", "file", "csv", "upload", "data"):
            if field in request.files:
                upload_file = request.files[field]
                break
        if upload_file is None and request.files:
            upload_file = next(iter(request.files.values()))
        if upload_file is not None:
            return upload_file.read(), upload_file.filename or "upload.csv"
        if request.data:
            return request.get_data(), (
                request.args.get("filename") or "raw-upload.csv"
            )
        return b"", ""

    def _apply_upload(data: bytes, filename: str):
        parsed = parse_csv_bytes(data)
        if not parsed.ok:
            return None, parsed
        version = db.create_version(
            app.config["DB_PATH"], parsed.rows, original_filename=filename
        )
        return version, parsed

    @app.post("/upload")
    def upload():
        data, filename = _extract_upload()
        if not data:
            flash("请先选择要上传的 CSV 文件（文件为空）。", "upload_error")
            return redirect(url_for("index") + "#upload")

        version, parsed = _apply_upload(data, filename)
        if version is None:
            for msg in parsed.errors:
                flash(msg, "upload_error")
            return redirect(url_for("index") + "#upload")

        flash(
            f"上传成功：已生成第 {version} 版（{len(parsed.rows)} 笔工单，"
            f"编码 {parsed.encoding}），整表已换版。",
            "upload_ok",
        )
        return redirect(url_for("index") + "#versions")

    @app.post("/api/upload")
    def api_upload():
        data, filename = _extract_upload()
        if not data:
            return jsonify({"error": "empty_upload",
                            "message": "没有收到 CSV 文件内容"}), 400
        version, parsed = _apply_upload(data, filename)
        if version is None:
            return jsonify({"error": "invalid_csv",
                            "messages": parsed.errors}), 422
        return jsonify({
            "ok": True, "version": version,
            "rows": len(parsed.rows), "encoding": parsed.encoding,
            "current_version": db.current_version(app.config["DB_PATH"]),
        }), 201

    @app.get("/api/orders")
    def api_orders():
        version = request.args.get("version", default="current")
        current = db.current_version(app.config["DB_PATH"])
        if version in (None, "", "current", "latest"):
            vid = current
        else:
            try:
                vid = int(version)
            except (TypeError, ValueError):
                return jsonify({"error": "bad_version"}), 400
        if vid is None or not db.version_exists(app.config["DB_PATH"], vid):
            return jsonify({"error": "unknown_version"}), 404
        rows = db.list_orders(app.config["DB_PATH"], vid, limit=None)
        return jsonify({
            "station": app.config["STATION_CODE"], "version": vid,
            "is_current": vid == current, "count": len(rows),
            "orders": [{"work_order": r["work_order"], "minutes": r["minutes"]}
                       for r in rows],
        })

    @app.get("/api/versions")
    def api_versions():
        rows = db.list_versions(app.config["DB_PATH"])
        current = rows[0]["id"] if rows else None
        return jsonify({
            "station": app.config["STATION_CODE"],
            "name": app.config["STATION_NAME"],
            "current_version": current,
            "versions": [
                {
                    "version": r["id"],
                    "month": r["month"],
                    "uploaded_at": r["uploaded_at"],
                    "filename": r["original_filename"],
                    "row_count": r["row_count"],
                    "is_current": r["id"] == current,
                }
                for r in rows
            ],
        })

    def _parse_intervals_arg() -> list[tuple[int, int]]:
        intervals: list[tuple[int, int]] = []
        # 批量形式：r=lo-hi（可重复）
        for token in request.args.getlist("r"):
            piece = token.strip()
            if "-" not in piece:
                raise ValueError(f"区间格式应为 lo-hi：{token}")
            lo_s, hi_s = piece.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            intervals.append((lo, hi))
        # 单个形式：lo=&hi=
        if request.args.get("lo") is not None or request.args.get("hi") is not None:
            lo = request.args.get("lo", type=int)
            hi = request.args.get("hi", type=int)
            if lo is None or hi is None:
                raise ValueError("lo 与 hi 必须同时给出且为整数")
            intervals.append((lo, hi))
        for lo, hi in intervals:
            if not (db.MIN_MINUTES <= lo <= db.MAX_MINUTES
                    and db.MIN_MINUTES <= hi <= db.MAX_MINUTES and lo <= hi):
                raise ValueError(
                    f"非法区间 [{lo},{hi}]，要求 0<=lo<=hi<=65535"
                )
        return intervals

    @app.get("/api/stats")
    def api_stats():
        version = request.args.get("version", type=int)
        if version is None:
            return jsonify({"error": "missing_version",
                            "message": "必须给出整数 version"}), 400
        if not db.version_exists(app.config["DB_PATH"], version):
            return jsonify({"error": "unknown_version",
                            "message": f"本站不存在版本 v{version}"}), 404

        try:
            intervals = _parse_intervals_arg()
        except (ValueError, TypeError) as exc:
            return jsonify({"error": "bad_interval", "message": str(exc)}), 400

        delay = app.config["STATS_DELAY_MS"]
        if delay:
            time.sleep(delay / 1000.0)

        total, counts = db.interval_counts(
            app.config["DB_PATH"], version, intervals
        )
        body = {
            "station": app.config["STATION_CODE"],
            "version": version,
            "total": total,
            "counts": counts,
        }
        # 单区间便捷字段，方便人工 curl 核对
        if len(intervals) == 1:
            body["lo"], body["hi"] = intervals[0]
            body["count"] = counts[0]
        return jsonify(body)

    @app.get("/api/my-flagged")
    def api_my_flagged():
        report_no = (request.args.get("report_no") or "").strip()
        if not report_no:
            return jsonify({"error": "missing_report_no"}), 400
        result = evaluate_report(report_no)
        state = result["state"]
        if state == "ok":
            return jsonify({
                "station": app.config["STATION_CODE"],
                "report_no": report_no,
                "version": result["version"],
                "threshold_num": result["threshold_num"],
                "threshold_den": result["threshold_den"],
                "threshold_real": result["threshold_real"],
                "threshold_text": result.get("threshold_text"),
                "count": len(result["orders"]),
                "orders": result["orders"],
            })
        if state == "version_mismatch":
            return jsonify({
                "error": "version_mismatch",
                "message": "本站当前版与报告所列版本不符，请重新核算。",
                "current_version": result["current_version"],
                "report_version": result["wanted_version"],
            }), 409
        status = 404 if state == "not_found" else 502
        code = "report_not_found" if state == "not_found" else "aggregator_error"
        return jsonify({"error": code, "message": result["error"]}), status

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    # 显式开线程：核算进行中也要能接收重报上传
    app.run(host="0.0.0.0", port=port, threaded=True)
