"""端到端实测：以子进程启动真实 Flask 服务（贴近 docker compose 形态）。

覆盖：
1. 健康检查 / CSV 校验 / 上传换版 / 版本 API / 区间计数 API；
2. 汇总核算结果与独立朴素排序对拍，报告用量 <= 33 请求 / 768 计数项；
3. 站点凭报告号查超阈工单（JSON + HTML）；
4. 重报后版本不符 -> 409 / “请重新核算”，不返回工单；
5. 选新版重新核算后恢复正常；
6. 停掉一站 -> 核算失败、不生成报告；
7. 单独的带延迟栈：核算进行中重报，验证统计始终读所选旧版（锁版）。

运行：PYTHONPATH=/tmp/pylibs python3 tests/e2e_run.py
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

PASS = 0
FAIL = 0
LOGDIR = tempfile.mkdtemp(prefix="repair_e2e_")


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def naive_oracle(a_minutes, b_minutes):
    allv = sorted(a_minutes + b_minutes)
    n = len(allv)
    i1 = (n + 3) // 4
    i3 = (3 * n + 3) // 4
    q1, q3 = allv[i1 - 1], allv[i3 - 1]
    num = 5 * q3 - 3 * q1
    return {
        "n": n, "q1": q1, "q3": q3, "num": num, "den": 2,
        "real": num / 2,
        "flag_a": sorted(m for m in a_minutes if 2 * m > num),
        "flag_b": sorted(m for m in b_minutes if 2 * m > num),
    }


def csv_bytes(rows, header=True):
    lines = []
    if header:
        lines.append("工单号,停机分钟")
    lines += [f"{wo},{m}" for wo, m in rows]
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def wait_health(port, timeout=25):
    url = f"http://127.0.0.1:{port}/healthz"
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            r = requests.get(url, timeout=2)
            if r.status_code == 200:
                return True
        except Exception as e:  # noqa
            last = e
        time.sleep(0.4)
    print("  server did not become healthy:", last)
    return False


def start_service(role, port, db_path, extra_env, log_name):
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PORT"] = str(port)
    env["DB_PATH"] = db_path
    env.update(extra_env)
    log = open(os.path.join(LOGDIR, log_name), "w")
    p = subprocess.Popen(
        [PY, "-m", f"app.{role}"], cwd=ROOT, env=env,
        stdout=log, stderr=subprocess.STDOUT,
    )
    return p, log


def stop(proc, log):
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        log.close()
    except Exception:
        pass


def db_report_count(path):
    import sqlite3
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    finally:
        con.close()


# 数据集（显式构造，覆盖小值/边界/离群）
A = [(f"A{i:03d}", m) for i, m in enumerate(
    [3, 5, 7, 8, 9, 10, 11, 12, 15, 18, 20, 22, 30, 45, 60,
     88, 120, 200, 900, 3000], start=1)]
B = [(f"B{i:03d}", m) for i, m in enumerate(
    [1, 2, 4, 6, 13, 16, 19, 25, 35, 50, 77, 99, 130, 160,
     210, 260, 320, 480, 1500, 5000], start=1)]
# 明显不同的第二版
A2 = [(f"C{i:03d}", m) for i, m in enumerate(
    [100, 101, 102, 103, 104, 105, 106, 107, 108, 109,
     110, 111, 112, 113, 114, 115, 116, 117, 118, 9000], start=1)]


def main():
    print(f"日志目录：{LOGDIR}")
    tmp = tempfile.mkdtemp(prefix="repair_e2e_data_")

    # ---------------- 功能栈 ----------------
    p_agg = free_port(); p_s1 = free_port(); p_s2 = free_port()
    agg_db = os.path.join(tmp, "agg.db")
    procs = []
    try:
        proc, log = start_service("station", p_s1, os.path.join(tmp, "s1.db"), {
            "STATION_CODE": "station1", "STATION_NAME": "维修站一",
            "AGGREGATOR_URL": f"http://127.0.0.1:{p_agg}",
        }, "s1.log"); procs.append((proc, log))
        proc2, log2 = start_service("station", p_s2, os.path.join(tmp, "s2.db"), {
            "STATION_CODE": "station2", "STATION_NAME": "维修站二",
            "AGGREGATOR_URL": f"http://127.0.0.1:{p_agg}",
        }, "s2.log"); procs.append((proc2, log2))
        procA, logA = start_service("aggregator", p_agg, agg_db, {
            "STATION1_CODE": "station1", "STATION1_NAME": "维修站一",
            "STATION1_URL": f"http://127.0.0.1:{p_s1}",
            "STATION2_CODE": "station2", "STATION2_NAME": "维修站二",
            "STATION2_URL": f"http://127.0.0.1:{p_s2}",
            "STATION1_PUBLIC_URL": f"http://127.0.0.1:{p_s1}",
            "STATION2_PUBLIC_URL": f"http://127.0.0.1:{p_s2}",
        }, "agg.log"); procs.append((procA, logA))

        for name, p in [("s1", p_s1), ("s2", p_s2), ("agg", p_agg)]:
            check(f"{name} 健康检查", wait_health(p))

        s1u, s2u, aggu = (f"http://127.0.0.1:{p_s1}",
                          f"http://127.0.0.1:{p_s2}",
                          f"http://127.0.0.1:{p_agg}")

        print("\n-- CSV 校验（真实 HTTP 上传）--")
        sess = requests.Session()
        r = sess.post(s1u + "/upload",
                      files={"csv_file": ("bad.csv", csv_bytes([("X", 1), ("X", 2)]),
                                          "text/csv")})
        check("重复工单号页面报错", "重复" in r.text)
        check("被拒后没有产生版本",
              requests.get(s1u + "/api/versions").json()["current_version"] is None)

        r = sess.post(s1u + "/upload",
                      files={"csv_file": ("empty.csv", b"", "text/csv")})
        check("空文件页面报错", "为空" in r.text)

        r = sess.post(s1u + "/upload",
                      files={"csv_file": ("badmin.csv",
                                          csv_bytes([("X", 70000)]), "text/csv")})
        check("越界分钟页面报错", "65535" in r.text)

        print("\n-- 正常上传 --")
        r = requests.post(s1u + "/upload",
                          files={"csv_file": ("A.csv", csv_bytes(A), "text/csv")})
        check("A 上传后 200", r.status_code == 200)
        r = requests.post(s2u + "/upload",
                          files={"csv_file": ("B.csv", csv_bytes(B), "text/csv")})
        check("B 上传后 200", r.status_code == 200)
        check("两站当前版均为 v1",
              requests.get(s1u + "/api/versions").json()["current_version"] == 1
              and requests.get(s2u + "/api/versions").json()["current_version"] == 1)

        print("\n-- 区间计数 API --")
        j = requests.get(s1u + "/api/stats?version=1").json()
        check("总数项", j["total"] == len(A), str(j))
        j = requests.get(s1u + "/api/stats?version=1&r=0-9").json()
        exp09 = sum(1 for _, m in A if m <= 9)
        check("闭区间 0-9 计数正确", j["counts"] == [exp09] and j["count"] == exp09, str(j))
        r = requests.get(s1u + "/api/stats?version=99")
        check("未知版返回 404", r.status_code == 404 and r.json()["error"] == "unknown_version")

        print("\n-- 汇总核算 R1 --")
        home = requests.get(aggu + "/")
        check("汇总页可打开且含两站", home.status_code == 200 and "维修站一" in home.text
              and "station2" in home.text)

        before = db_report_count(agg_db)
        r = requests.post(aggu + "/calculate",
                          data={"station1_version": "1", "station2_version": "1"},
                          allow_redirects=False, timeout=60)
        check("核算成功 302 到报告页",
              r.status_code == 302 and "/reports/" in r.headers.get("Location", ""),
              f"{r.status_code} {r.headers.get('Location')}")
        report_no = r.headers["Location"].rstrip("/").split("/")[-1]
        check("报告号形态 R...", report_no.startswith("R"))
        check("报告已落库", db_report_count(agg_db) == before + 1)

        rep = requests.get(f"{aggu}/api/reports/{report_no}").json()
        ora = naive_oracle([m for _, m in A], [m for _, m in B])
        check("n/Q1/Q3/阈值与朴素排序一致",
              (rep["n"], rep["q1"], rep["q3"], rep["threshold_num"])
              == (ora["n"], ora["q1"], ora["q3"], ora["num"]),
              f"got {rep['n']},{rep['q1']},{rep['q3']},{rep['threshold_num']} "
              f"exp {ora}")

        for u in rep["usage"]["stations"]:
            check(f"{u['code']} HTTP 请求 {u['http_requests']}<=33",
                  u["http_requests"] <= 33, str(u))
            check(f"{u['code']} 区间统计次数 {u['stat_operations']}<=33",
                  u["stat_operations"] <= 33, str(u))
            check(f"{u['code']} 计数项 {u['count_items']}<=768（含总数）",
                  u["count_items"] <= 768, str(u))
            check(f"{u['code']} within_limits 标记", u["within_limits"] is True)
        check("用量中记录两站版本均为 1",
              all(u["version"] == 1 for u in rep["usage"]["stations"]))

        html = requests.get(f"{aggu}/reports/{report_no}").text
        check("报告 HTML 列出版本", "v1" in html and report_no in html)
        check("报告 HTML 列出实际用量",
              "实际用量" in html and "HTTP 统计请求" in html and "768" in html)

        print("\n-- 站点凭报告号查单（版本一致）--")
        mj1 = requests.get(f"{s1u}/api/my-flagged",
                           params={"report_no": report_no})
        check("站一 JSON 200", mj1.status_code == 200, mj1.text[:200])
        got1 = sorted(o["minutes"] for o in mj1.json()["orders"])
        check("站一超阈名单正确", got1 == ora["flag_a"], f"{got1} vs {ora['flag_a']}")
        mj2 = requests.get(f"{s2u}/api/my-flagged",
                           params={"report_no": report_no})
        got2 = sorted(o["minutes"] for o in mj2.json()["orders"])
        check("站二超阈名单正确", mj2.status_code == 200 and got2 == ora["flag_b"],
              f"{got2} vs {ora['flag_b']}")

        page1 = requests.get(s1u + "/", params={"report_no": report_no}).text
        check("站一操作页展示工单", "超过复核阈值" in page1 and "A019" in page1)
        check("一致时不显示换版警告", "请重算" not in page1)

        print("\n-- 站一重报 -> 版本不符 --")
        requests.post(s1u + "/upload",
                      files={"csv_file": ("A2.csv", csv_bytes(A2), "text/csv")})
        check("站一当前版变为 2",
              requests.get(s1u + "/api/versions").json()["current_version"] == 2)
        r = requests.get(s1u + "/api/my-flagged",
                          params={"report_no": report_no})
        check("旧报告返回 409 version_mismatch",
              r.status_code == 409 and r.json()["error"] == "version_mismatch"
              and r.json()["current_version"] == 2
              and r.json()["report_version"] == 1, r.text[:200])
        page = requests.get(s1u + "/", params={"report_no": report_no}).text
        check("页面只提示重算且不泄露旧名单",
              "请重算" in page and "重新核算" in page and "A019" not in page)

        print("\n-- 按 v2/v1 重新核算 R2 --")
        r = requests.post(aggu + "/calculate",
                          data={"station1_version": "2", "station2_version": "1"},
                          allow_redirects=False, timeout=60)
        check("R2 成功", r.status_code == 302 and "/reports/" in r.headers["Location"])
        rno2 = r.headers["Location"].rstrip("/").split("/")[-1]
        rep2 = requests.get(f"{aggu}/api/reports/{rno2}").json()
        ora2 = naive_oracle([m for _, m in A2], [m for _, m in B])
        check("R2 结果与 A2+B 朴素结果一致",
              (rep2["q1"], rep2["q3"], rep2["threshold_num"])
              == (ora2["q1"], ora2["q3"], ora2["num"]),
              f"{rep2['q1']},{rep2['q3']},{rep2['threshold_num']} vs {ora2}")
        mj = requests.get(f"{s1u}/api/my-flagged", params={"report_no": rno2}).json()
        check("站一按 R2 查到新版名单",
              sorted(o["minutes"] for o in mj["orders"]) == ora2["flag_a"])
        mj = requests.get(f"{s2u}/api/my-flagged", params={"report_no": rno2}).json()
        check("站二版本未变，R2 名单正确",
              sorted(o["minutes"] for o in mj["orders"]) == ora2["flag_b"])

        print("\n-- 同内容重报再换版：版号不符即整页不出现工单 --")
        requests.post(s1u + "/upload",
                      files={"csv_file": ("A2-again.csv", csv_bytes(A2), "text/csv")})
        check("站一当前版变为 3（内容与 v2 相同）",
              requests.get(s1u + "/api/versions").json()["current_version"] == 3)
        r = requests.get(s1u + "/api/my-flagged", params={"report_no": rno2})
        check("同内容换版后旧报告仍 409", r.status_code == 409
              and r.json()["current_version"] == 3
              and r.json()["report_version"] == 2)
        page3 = requests.get(s1u + "/", params={"report_no": rno2}).text
        check("不符页只有重算提示，不含任何 C 开头工单号",
              "请重算" in page3 and "C020" not in page3 and "C001" not in page3)
        # 重新按 v3/v1 核算后，同内容名单恢复
        r = requests.post(aggu + "/calculate",
                          data={"station1_version": "3", "station2_version": "1"},
                          allow_redirects=False, timeout=60)
        rno3 = r.headers["Location"].rstrip("/").split("/")[-1]
        mj = requests.get(f"{s1u}/api/my-flagged", params={"report_no": rno3})
        check("按 v3 新报告可重新查到名单", mj.status_code == 200
              and sorted(o["minutes"] for o in mj.json()["orders"]) == ora2["flag_a"])

        print("\n-- 报告号异常路径 --")
        r = requests.get(s1u + "/api/my-flagged", params={"report_no": "R-NOPE"})
        check("不存在报告 -> 404", r.status_code == 404
              and r.json()["error"] == "report_not_found")
        page = requests.get(s1u + "/", params={"report_no": "R-NOPE"}).text
        check("页面提示查无此报告", "查无此报告" in page)
        r = requests.get(f"{aggu}/api/reports/R-NOPE")
        check("汇总端未知报告 404", r.status_code == 404)

        print("\n-- 停站二：统计失败不出报告 --")
        stop(proc2, log2)
        procs.remove((proc2, log2))
        time.sleep(1.0)
        before_fail = db_report_count(agg_db)
        sess = requests.Session()
        # 先拿一次首页建立 cookie 容器，再 POST 不跟随，随后带 flash cookie 看首页
        sess.get(aggu + "/")
        r = sess.post(aggu + "/calculate",
                      data={"station1_version": "2", "station2_version": "1"},
                      allow_redirects=False, timeout=60)
        check("失败后重定向回核算区",
              r.status_code == 302 and r.headers.get("Location", "").endswith("#calculate"),
              r.headers.get("Location", ""))
        home2 = sess.get(aggu + "/").text
        check("汇总页显示统计失败", "统计失败" in home2)
        check("失败没有新增报告", db_report_count(agg_db) == before_fail)

    finally:
        for p, lg in procs:
            stop(p, lg)

    # ---------------- 核算中重报（锁版）栈 ----------------
    print("\n-- 核算进行中重报：统计始终读所选版 --")
    c_agg = free_port(); c_s1 = free_port(); c_s2 = free_port()
    c_agg_db = os.path.join(tempfile.mkdtemp(prefix="repair_conc_"), "agg.db")
    cprocs = []
    try:
        cp1, cl1 = start_service("station", c_s1, c_agg_db.replace("agg.db", "s1.db"), {
            "STATION_CODE": "station1", "STATION_NAME": "维修站一",
            "AGGREGATOR_URL": f"http://127.0.0.1:{c_agg}",
            "STATS_DELAY_MS": "400",
        }, "c_s1.log"); cprocs.append((cp1, cl1))
        cp2, cl2 = start_service("station", c_s2, c_agg_db.replace("agg.db", "s2.db"), {
            "STATION_CODE": "station2", "STATION_NAME": "维修站二",
            "AGGREGATOR_URL": f"http://127.0.0.1:{c_agg}",
        }, "c_s2.log"); cprocs.append((cp2, cl2))
        cpA, clA = start_service("aggregator", c_agg, c_agg_db, {
            "STATION1_CODE": "station1", "STATION1_URL": f"http://127.0.0.1:{c_s1}",
            "STATION2_CODE": "station2", "STATION2_URL": f"http://127.0.0.1:{c_s2}",
        }, "c_agg.log"); cprocs.append((cpA, clA))
        check("并发栈健康", all(wait_health(p) for p in (c_s1, c_s2, c_agg)))

        cu1 = f"http://127.0.0.1:{c_s1}"
        cu2 = f"http://127.0.0.1:{c_s2}"
        cag = f"http://127.0.0.1:{c_agg}"
        requests.post(cu1 + "/upload",
                      files={"csv_file": ("A.csv", csv_bytes(A), "text/csv")})
        requests.post(cu2 + "/upload",
                      files={"csv_file": ("B.csv", csv_bytes(B), "text/csv")})

        box = {}

        def do_calc():
            t0 = time.time()
            try:
                rr = requests.post(cag + "/calculate",
                                   data={"station1_version": "1",
                                         "station2_version": "1"},
                                   allow_redirects=False, timeout=90)
                box["status"] = rr.status_code
                box["loc"] = rr.headers.get("Location", "")
            except Exception as e:  # noqa
                box["err"] = repr(e)
            box["calc_seconds"] = time.time() - t0

        th = threading.Thread(target=do_calc)
        th.start()
        time.sleep(1.5)  # 核算已开始且在逐轮统计中
        calc_running_at_upload = th.is_alive()
        t_up = time.time()
        ur = requests.post(cu1 + "/upload",
                           files={"csv_file": ("A2.csv", csv_bytes(A2), "text/csv")},
                           timeout=30)
        box["upload_seconds_offset"] = time.time() - t_up
        th.join(timeout=90)

        check("上传发生时核算仍在进行（交错确实发生）", calc_running_at_upload)
        check("核算线程正常返回 302", box.get("status") == 302
              and "/reports/" in box.get("loc", ""), str(box))
        print(f"     核算耗时 {box.get('calc_seconds'):.2f}s，"
              f"中途重报请求耗时 {box.get('upload_seconds_offset'):.2f}s")

        crno = box["loc"].rstrip("/").split("/")[-1]
        crep = requests.get(f"{cag}/api/reports/{crno}").json()
        old = naive_oracle([m for _, m in A], [m for _, m in B])
        new = naive_oracle([m for _, m in A2], [m for _, m in B])
        check("报告锁定站一 v1",
              [u for u in crep["usage"]["stations"] if u["code"] == "station1"][0]["version"] == 1)
        check("核算中重报后结果仍等于旧版 A+B",
              (crep["q1"], crep["q3"], crep["threshold_num"])
              == (old["q1"], old["q3"], old["num"]),
              f"{crep['q1']},{crep['q3']},{crep['threshold_num']} vs old {old}")
        check("旧版结果确实不同于新版（测试有效）",
              (old["q1"], old["q3"], old["num"])
              != (new["q1"], new["q3"], new["num"]),
              f"old={old['q1']},{old['q3']},{old['num']} new={new}")
        check("站一当前已是 v2",
              requests.get(cu1 + "/api/versions").json()["current_version"] == 2)
        rr = requests.get(cu1 + "/api/my-flagged", params={"report_no": crno})
        check("核算后凭锁版报告查站一 -> 409 提示重算", rr.status_code == 409
              and rr.json()["current_version"] == 2
              and rr.json()["report_version"] == 1)
    finally:
        for p, lg in cprocs:
            stop(p, lg)

    print(f"\n########## E2E 结果：{PASS} passed, {FAIL} failed ##########")
    if FAIL:
        print("服务日志位于", LOGDIR)
        for fn in sorted(os.listdir(LOGDIR)):
            print(f"----- {fn} -----")
            with open(os.path.join(LOGDIR, fn)) as f:
                print(f.read()[-3000:])
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
