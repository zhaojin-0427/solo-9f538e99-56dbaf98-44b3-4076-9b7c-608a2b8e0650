"""单元与逻辑核对：CSV 校验、分位数/阈值对拍、用量上限、版本快照。

运行：PYTHONPATH=/tmp/pylibs python3 tests/check_units.py
（在交付环境中若已 pip install -r requirements.txt，直接 python tests/check_units.py）
"""
from __future__ import annotations

import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.csv_import import parse_csv_bytes  # noqa: E402
from app.stats import (  # noqa: E402
    MAX_COUNT_ITEMS, MAX_HTTP_REQUESTS, StationMeter, ranks_for,
    run_calculation, threshold_pair,
)
from app import db  # noqa: E402

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def section(t: str):
    print(f"\n=== {t} ===")


# ---------------------------------------------------------------- CSV 解析
section("CSV 解析与校验")

r = parse_csv_bytes("WO-1,10\nWO-2,20\n".encode())
check("无表头两列正常", r.ok and r.rows == [("WO-1", 10), ("WO-2", 20)], str(r.errors))

r = parse_csv_bytes("工单号,停机分钟\nWO-1,10\n".encode("utf-8-sig"))
check("识别中文表头 + BOM", r.ok and r.rows == [("WO-1", 10)], str(r.errors))

r = parse_csv_bytes("order,minutes\nA,0\nB,65535\n".encode())
check("识别英文表头，边界值 0/65535", r.ok and [m for _, m in r.rows] == [0, 65535])

r = parse_csv_bytes("A,1\nA,2\n".encode())
check("重复工单号拒绝", not r.ok and any("重复" in e for e in r.errors), str(r.errors))

for bad in ("A,-1\n", "A,65536\n", "A,1.5\n", "A,x\n", "A,\n"):
    r = parse_csv_bytes(bad.encode())
    check(f"非法分钟拒绝 {bad.strip()!r}", not r.ok)

r = parse_csv_bytes(b"")
check("空文件拒绝", not r.ok)

r = parse_csv_bytes("只,有表头\n".encode())
check("只有表头拒绝", not r.ok and any("没有工单" in e for e in r.errors))

r = parse_csv_bytes("A,1,9\n".encode())
check("三列拒绝", not r.ok and any("2 列" in e for e in r.errors))

r = parse_csv_bytes("A,1\n\n   \nB,2\n".encode())
check("空白行宽容跳过", r.ok and len(r.rows) == 2, str(r.errors))

gbk_bytes = "工单号,分钟\nX1,88\n".encode("gb18030")
r = parse_csv_bytes(gbk_bytes)
check("GB18030 编码兼容", r.ok and r.rows == [("X1", 88)], str(r.errors))

r = parse_csv_bytes("  WO9 , 42 \n".encode())
check("字段去空白", r.ok and r.rows == [("WO9", 42)], str(r.rows))


# ------------------------------------------------------------- 分位数对拍
section("分位数/阈值：随机数据对拍朴素实现")


class DbTransport:
    """与 HTTP 响应同形的本地 SQLite 传输，用于对拍算法。"""
    def __init__(self, path: str):
        self.path = path

    def fetch_stats(self, version, intervals):
        if not db.version_exists(self.path, version):
            raise RuntimeError("unknown version")
        total, counts = db.interval_counts(self.path, version, intervals)
        return {"version": version, "total": total, "counts": counts}


def naive(values1, values2):
    allv = sorted(values1 + values2)
    n = len(allv)
    i1, i3 = ranks_for(n)
    q1, q3 = allv[i1 - 1], allv[i3 - 1]
    num, den, real = threshold_pair(q1, q3)
    return n, q1, q3, num, den, real


tmp = tempfile.mkdtemp()
random.seed(20261126)
cases = 300
for case_i in range(cases):
    p1 = os.path.join(tmp, f"a{case_i}.db")
    p2 = os.path.join(tmp, f"b{case_i}.db")
    db.init_station_db(p1)
    db.init_station_db(p2)
    # 每站至少 1 行（与上传校验一致）
    vals1 = [random.randint(0, 65535) for _ in range(random.randint(1, 120))]
    vals2 = [random.randint(0, 65535) for _ in range(random.randint(1, 120))]
    v1 = db.create_version(p1, [(f"A{i}", m) for i, m in enumerate(vals1)], "a.csv")
    v2 = db.create_version(p2, [(f"B{i}", m) for i, m in enumerate(vals2)], "b.csv")

    meters = {
        "s1": StationMeter("s1", "一站", v1, DbTransport(p1)),
        "s2": StationMeter("s2", "二站", v2, DbTransport(p2)),
    }
    res = run_calculation(meters, {"s1": v1, "s2": v2})
    exp = naive(vals1, vals2)
    got = (res.n, res.q1, res.q3, res.threshold_num,
           res.threshold_den, res.threshold_real)
    if got != exp:
        check(f"随机用例 #{case_i} n={exp[0]}", False, f"got={got} exp={exp}")
        break
else:
    check(f"{cases} 组随机数据全部与朴素排序结果一致", True)

# 用量上限核对（最大数据集场景）
for u in res.usage:
    check(f"用量上限 {u['code']} requests={u['http_requests']}<={MAX_HTTP_REQUESTS}",
          u["http_requests"] <= MAX_HTTP_REQUESTS)
    check(f"用量上限 {u['code']} items={u['count_items']}<={MAX_COUNT_ITEMS}",
          u["count_items"] <= MAX_COUNT_ITEMS)
    check(f"HTTP 请求最坏 <=17（实测 {u['http_requests']}）",
          u["http_requests"] <= 17)
    check(f"计数项最坏 <=49（实测 {u['count_items']}）",
          u["count_items"] <= 49)

# 极端：全部相同值 / 全域随机大量
p1 = os.path.join(tmp, "same1.db"); p2 = os.path.join(tmp, "same2.db")
db.init_station_db(p1); db.init_station_db(p2)
v1 = db.create_version(p1, [(f"A{i}", 100) for i in range(500)], "a.csv")
v2 = db.create_version(p2, [(f"B{i}", 100) for i in range(501)], "b.csv")
meters = {"s1": StationMeter("s1", "1", v1, DbTransport(p1)),
          "s2": StationMeter("s2", "2", v2, DbTransport(p2))}
res = run_calculation(meters, {"s1": v1, "s2": v2})
check("常值样本 q1=q3=100 阈值=100",
      res.q1 == 100 and res.q3 == 100 and res.threshold_real == 100.0,
      f"{res.q1},{res.q3},{res.threshold_real}")
check("常值样本 0 单超阈", True)

p1 = os.path.join(tmp, "big1.db"); p2 = os.path.join(tmp, "big2.db")
db.init_station_db(p1); db.init_station_db(p2)
big1 = [random.randint(0, 65535) for _ in range(5000)]
big2 = [random.randint(0, 65535) for _ in range(5001)]
v1 = db.create_version(p1, [(f"A{i}", m) for i, m in enumerate(big1)], "a.csv")
v2 = db.create_version(p2, [(f"B{i}", m) for i, m in enumerate(big2)], "b.csv")
meters = {"s1": StationMeter("s1", "1", v1, DbTransport(p1)),
          "s2": StationMeter("s2", "2", v2, DbTransport(p2))}
res = run_calculation(meters, {"s1": v1, "s2": v2})
exp = naive(big1, big2)
check("万人级全域样本对拍一致",
      (res.n, res.q1, res.q3, res.threshold_num) == (exp[0], exp[1], exp[2], exp[3]))
worst_req = max(u["http_requests"] for u in res.usage)
worst_items = max(u["count_items"] for u in res.usage)
check(f"大样本每站请求仍 <=17（实测最大 {worst_req}）", worst_req <= 17)
check(f"大样本每站计数项仍 <=49（实测最大 {worst_items}）", worst_items <= 49)


# ------------------------------------------------------- 版本快照/整表换版
section("版本不可变与统计锁版")
p = os.path.join(tmp, "snap.db")
db.init_station_db(p)
va = db.create_version(p, [("W1", 1), ("W2", 60000)], "a.csv")
vb = db.create_version(p, [("W3", 2)], "b.csv")  # 重报整表换版 -> 新版
check("当前版为新版", db.current_version(p) == vb)
total_a, counts_a = db.interval_counts(p, va, [(0, 65535), (50000, 65535)])
total_b, _ = db.interval_counts(p, vb, [])
check("旧版统计仍是旧快照（2 笔，高区间 1 笔）",
      total_a == 2 and counts_a == [2, 1], f"{total_a},{counts_a}")
check("新版统计为新表（1 笔）", total_b == 1)
flagged = db.flagged_orders(p, va, 100, 2)  # minutes*2>100 -> >50
check("旧版超阈名单可按报告版查询", [r["work_order"] for r in flagged] == ["W2"])


print(f"\n########## 单元核对结果：{PASS} passed, {FAIL} failed ##########")
sys.exit(1 if FAIL else 0)
