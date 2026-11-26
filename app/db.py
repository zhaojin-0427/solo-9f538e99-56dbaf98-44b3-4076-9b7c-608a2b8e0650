"""SQLite 持久层：站点工单库与汇总端报告库。

站点库中每次 CSV 重报都会生成一个新的不可变 version，当前版即最大 id；
旧版保留是为了让汇总核算以及报告核验始终读到“所选版”的快照。
"""
from __future__ import annotations

import os
import sqlite3
import datetime
from typing import Iterable, Sequence

# 停机分钟的合法整数域（含端点）
MIN_MINUTES = 0
MAX_MINUTES = 65535


def now_iso() -> str:
    return datetime.datetime.now().replace(microsecond=0).isoformat(timespec="seconds")


def current_month() -> str:
    return datetime.date.today().strftime("%Y-%m")


def _connect(db_path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


STATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    month             TEXT    NOT NULL,
    original_filename TEXT,
    uploaded_at       TEXT    NOT NULL,
    row_count         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL REFERENCES versions(id),
    work_order TEXT    NOT NULL,
    minutes    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_version_minutes
    ON orders(version_id, minutes);
CREATE INDEX IF NOT EXISTS idx_orders_version_wo
    ON orders(version_id, work_order);
"""

AGG_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    report_no     TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    n             INTEGER NOT NULL,
    rank_q1       INTEGER NOT NULL,
    rank_q3       INTEGER NOT NULL,
    q1            INTEGER NOT NULL,
    q3            INTEGER NOT NULL,
    iqr           INTEGER NOT NULL,
    threshold_num INTEGER NOT NULL,
    threshold_den INTEGER NOT NULL,
    threshold_real REAL   NOT NULL,
    s1_code       TEXT NOT NULL,
    s1_name       TEXT NOT NULL,
    s1_version    INTEGER NOT NULL,
    s2_code       TEXT NOT NULL,
    s2_name       TEXT NOT NULL,
    s2_version    INTEGER NOT NULL,
    usage_json    TEXT NOT NULL
);
"""


def init_station_db(db_path: str) -> None:
    conn = _connect(db_path)
    try:
        # WAL：核算读旧版快照时，重报写入不被阻塞
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(STATION_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def init_agg_db(db_path: str) -> None:
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(AGG_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def create_version(
    db_path: str,
    rows: Sequence[tuple[str, int]],
    original_filename: str,
    month: str | None = None,
) -> int:
    """整表换版：一个事务内写入新版及全部工单，返回新版号。"""
    month = month or current_month()
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO versions(month, original_filename, uploaded_at, row_count)"
            " VALUES (?, ?, ?, ?)",
            (month, original_filename, now_iso(), len(rows)),
        )
        version_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO orders(version_id, work_order, minutes) VALUES (?, ?, ?)",
            [(version_id, wo, minutes) for wo, minutes in rows],
        )
        conn.commit()
        return version_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_versions(db_path: str) -> list[sqlite3.Row]:
    conn = _connect(db_path)
    try:
        return list(
            conn.execute(
                "SELECT id, month, original_filename, uploaded_at, row_count"
                " FROM versions ORDER BY id DESC"
            )
        )
    finally:
        conn.close()


def current_version(db_path: str) -> int | None:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT MAX(id) AS m FROM versions").fetchone()
        return None if row["m"] is None else int(row["m"])
    finally:
        conn.close()


def version_exists(db_path: str, version: int) -> bool:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM versions WHERE id=?", (version,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def interval_counts(
    db_path: str, version: int, intervals: Iterable[tuple[int, int]]
) -> tuple[int, list[int]]:
    """返回 (该版总数, 各闭区间 [lo, hi] 内的工单计数)。"""
    intervals = list(intervals)
    conn = _connect(db_path)
    try:
        total = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM orders WHERE version_id=?", (version,)
            ).fetchone()["c"]
        )
        counts: list[int] = []
        for lo, hi in intervals:
            c = conn.execute(
                "SELECT COUNT(*) AS c FROM orders"
                " WHERE version_id=? AND minutes BETWEEN ? AND ?",
                (version, lo, hi),
            ).fetchone()["c"]
            counts.append(int(c))
        return total, counts
    finally:
        conn.close()


def list_orders(
    db_path: str, version: int, limit: int | None = 500
) -> list[sqlite3.Row]:
    conn = _connect(db_path)
    try:
        sql = ("SELECT work_order, minutes FROM orders WHERE version_id=?"
               " ORDER BY id ASC")
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return list(conn.execute(sql, (version,)))
    finally:
        conn.close()


def flagged_orders(
    db_path: str, version: int, threshold_num: int, threshold_den: int = 2
) -> list[sqlite3.Row]:
    """该版中严格超过阈值的工单；用整数交叉相乘避免浮点误差。

    minutes > threshold_num / threshold_den
      <=> minutes * threshold_den > threshold_num（threshold_den > 0）
    """
    conn = _connect(db_path)
    try:
        return list(
            conn.execute(
                "SELECT work_order, minutes FROM orders"
                " WHERE version_id=? AND minutes * ? > ?"
                " ORDER BY minutes DESC, work_order ASC",
                (version, threshold_den, threshold_num),
            )
        )
    finally:
        conn.close()


def insert_report(db_path: str, report: dict) -> None:
    import json

    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO reports(report_no, created_at, n, rank_q1, rank_q3,"
            " q1, q3, iqr, threshold_num, threshold_den, threshold_real,"
            " s1_code, s1_name, s1_version, s2_code, s2_name, s2_version,"
            " usage_json)"
            " VALUES (:report_no,:created_at,:n,:rank_q1,:rank_q3,:q1,:q3,:iqr,"
            " :threshold_num,:threshold_den,:threshold_real,"
            " :s1_code,:s1_name,:s1_version,:s2_code,:s2_name,:s2_version,"
            " :usage_json)",
            {
                **{k: report[k] for k in (
                    "report_no", "created_at", "n", "rank_q1", "rank_q3",
                    "q1", "q3", "iqr", "threshold_num", "threshold_den",
                    "threshold_real", "s1_code", "s1_name", "s1_version",
                    "s2_code", "s2_name", "s2_version",
                )},
                "usage_json": json.dumps(report["usage"], ensure_ascii=False),
            },
        )
        conn.commit()
    finally:
        conn.close()


def get_report(db_path: str, report_no: str) -> dict | None:
    import json

    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM reports WHERE report_no=?", (report_no,)
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["usage"] = json.loads(d.pop("usage_json"))
        return d
    finally:
        conn.close()


def list_reports(db_path: str, limit: int = 20) -> list[sqlite3.Row]:
    conn = _connect(db_path)
    try:
        return list(
            conn.execute(
                "SELECT report_no, created_at, n, q1, q3, threshold_real,"
                " s1_code, s1_name, s1_version, s2_code, s2_name, s2_version"
                " FROM reports ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            )
        )
    finally:
        conn.close()
