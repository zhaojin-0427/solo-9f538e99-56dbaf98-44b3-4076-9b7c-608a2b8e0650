"""区间计数协议、用量计量与跨两站四分位核算。

核算只依赖站点的“版号 + 闭区间计数”接口，不读取工单明细。

用量约束（任务书）：
* 每次核算对每站最多 33 次统计请求；
* 每站接收的计数项最多 768 项，总数也计 1 项。

实现采用“并行二分定位两个次序统计量”：
* 先 1 次请求取该版总数（1 个计数项）；
* 值域只有 0..65535 共 65536=2^16 个整数，Q1/Q3 的二分各最多 16 轮；
* 同一轮把两个探测上界合并在 **1 个 HTTP 请求** 中发给站点
  （重复的上界只发 1 个区间）。

因此每站最坏：
* HTTP 统计请求 <= 1 + 16 = 17；
* 若把每个区间探测都按“一次统计”计，也只有 1 + 32 = 33；
* 计数项（每个响应的 total 计 1 项，外加区间计数）
  <= 1 + 16 * 3 = 49。
均明显低于任务书上限。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

DOMAIN_MIN = 0
DOMAIN_MAX = 65535
MAX_HTTP_REQUESTS = 33
MAX_COUNT_ITEMS = 768


class StatsError(RuntimeError):
    """站点统计不可用（网络、5xx、版号不存在、报文异常等）。"""

    def __init__(self, station_code: str, message: str):
        self.station_code = station_code
        super().__init__(f"[{station_code}] {message}")


def ranks_for(n: int) -> tuple[int, int]:
    """n 笔工单升序后，下/上四分位的 1 基位置：ceil(n/4)、ceil(3n/4)。"""
    if n <= 0:
        raise ValueError("n must be positive")
    return (n + 3) // 4, (3 * n + 3) // 4


def threshold_pair(q1: int, q3: int) -> tuple[int, int, float]:
    """阈值 = Q3 + 1.5*(Q3-Q1)。

    返回精确分数 (threshold_num, threshold_den=2) 与浮点值。
    """
    num = 5 * q3 - 3 * q1
    den = 2
    return num, den, num / den


def format_threshold(num: int, den: int = 2) -> str:
    """把精确分数阈值格式化为易读文本（分母固定为 2 时只有整数或 .5）。"""
    if num % den == 0:
        return str(num // den)
    if den == 2:
        return f"{num // 2}.5"
    return f"{num / den:g}"


class HttpStatsTransport:
    """通过 HTTP GET 调用站点 /api/stats。"""

    def __init__(self, base_url: str, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def build_url(self, version: int,
                  intervals: list[tuple[int, int]]) -> str:
        params: list[tuple[str, str]] = [("version", str(version))]
        for lo, hi in intervals:
            params.append(("r", f"{lo}-{hi}"))
        return self.base_url + "/api/stats?" + urllib.parse.urlencode(params)

    def fetch_stats(self, version: int,
                    intervals: list[tuple[int, int]]) -> dict:
        url = self.build_url(version, intervals)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                raw = resp.read().decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read().decode("utf-8", "replace"))
                detail = payload.get("error") or payload.get("message") or ""
            except Exception:
                pass
            raise StatsError(
                "", f"统计接口返回 HTTP {exc.code} {detail}".strip()
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise StatsError("", f"无法连接统计接口：{exc}") from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StatsError("", f"统计接口返回了无法解析的 JSON：{exc}") from exc


@dataclass
class StationMeter:
    code: str
    name: str
    version: int
    transport: HttpStatsTransport | object
    requests: int = 0          # HTTP 统计请求数
    items: int = 0             # 接收计数项（total 每项计 1）
    interval_probes: int = 0   # 区间计数个数（不含 total）

    def stats(self, intervals: list[tuple[int, int]]) -> tuple[int, list[int]]:
        payload = self.transport.fetch_stats(self.version, intervals)  # type: ignore[attr-defined]
        if not isinstance(payload, dict):
            raise StatsError(self.code, "统计报文不是 JSON 对象")

        got_version = payload.get("version")
        if got_version != self.version:
            raise StatsError(
                self.code,
                f"统计读版不一致：请求 v{self.version}，站点返回 v{got_version}"
                "（可能所选版已被清理）",
            )

        total = payload.get("total")
        counts = payload.get("counts", [])
        if not isinstance(total, int) or not isinstance(counts, list):
            raise StatsError(self.code, "统计报文缺少整数 total/counts")
        if len(counts) != len(intervals):
            raise StatsError(
                self.code,
                f"区间计数个数不符：请求 {len(intervals)}，收到 {len(counts)}",
            )
        if not all(isinstance(c, int) and c >= 0 for c in counts):
            raise StatsError(self.code, "存在非法区间计数")

        self.requests += 1
        self.items += 1 + len(counts)  # 总数也算一项
        self.interval_probes += len(counts)
        return total, counts

    def total_count(self) -> int:
        total, _ = self.stats([])
        return total

    def usage(self) -> dict:
        # run_calculation 开头固定有 1 次“取总数”统计；
        # 之后每个区间探测各是 1 次区间统计。两种口径都不超过 33。
        interval_operations = self.interval_probes + 1
        return {
            "code": self.code,
            "name": self.name,
            "version": self.version,
            "http_requests": self.requests,
            "stat_operations": interval_operations,
            "count_items": self.items,
            "interval_probes": self.interval_probes,
            "request_limit": MAX_HTTP_REQUESTS,
            "item_limit": MAX_COUNT_ITEMS,
            "within_limits": (
                self.requests <= MAX_HTTP_REQUESTS
                and interval_operations <= MAX_HTTP_REQUESTS
                and self.items <= MAX_COUNT_ITEMS
            ),
        }


class _BinarySearch:
    """在固定整数值域内寻找第 rank 个次序统计量（下界二分）。"""

    def __init__(self, rank: int):
        self.rank = rank
        self.lo = DOMAIN_MIN
        self.hi = DOMAIN_MAX
        self.answer: int | None = None

    @property
    def resolved(self) -> bool:
        return self.answer is not None

    def mid(self) -> int:
        return (self.lo + self.hi) // 2

    def update(self, cumulative: int) -> None:
        mid = self.mid()
        if cumulative >= self.rank:
            self.hi = mid
        else:
            self.lo = mid + 1
        if self.lo == self.hi:
            self.answer = self.lo


@dataclass
class CalculationResult:
    n: int
    rank_q1: int
    rank_q3: int
    q1: int
    q3: int
    iqr: int
    threshold_num: int
    threshold_den: int
    threshold_real: float
    usage: list[dict] = field(default_factory=list)
    elapsed_ms: int = 0

    def report_usage(self) -> dict:
        return {
            "stations": self.usage,
            "total_http_requests": sum(u["http_requests"] for u in self.usage),
            "total_count_items": sum(u["count_items"] for u in self.usage),
            "elapsed_ms": self.elapsed_ms,
        }


def run_calculation(meters: dict[str, StationMeter],
                    versions: dict[str, int]) -> CalculationResult:
    """对两站所选版执行完整核算。任一站失败即抛 StatsError，不出报告。"""
    started = time.monotonic()
    if set(meters) != set(versions):
        raise StatsError("-", "站点配置与报送版不匹配")

    totals: dict[str, int] = {}
    for code, meter in meters.items():
        totals[code] = meter.total_count()  # 任一站异常直接向上抛

    n = sum(totals.values())
    if n <= 0:
        raise StatsError("-", "两站所选版合计 0 笔工单，无法计算四分位")

    rank_q1, rank_q3 = ranks_for(n)
    searches = [_BinarySearch(rank_q1), _BinarySearch(rank_q3)]

    # 65536 个候选值最多 16 轮；留一个防御性上限
    for _round in range(20):
        active = [s for s in searches if not s.resolved]
        if not active:
            break

        # 同一轮两个 mid 可能相同：去重后每站只发必要区间
        mids = sorted({s.mid() for s in active})
        intervals = [(0, m) for m in mids]
        cumulative = {m: 0 for m in mids}

        for code, meter in meters.items():
            try:
                _total, counts = meter.stats(intervals)
            except StatsError as exc:
                if not exc.station_code:
                    exc.station_code = code
                raise
            for m, c in zip(mids, counts):
                cumulative[m] += c

        for search in active:
            search.update(cumulative[search.mid()])
    else:
        raise StatsError("-", "四分位二分搜索超过最大轮数")

    if searches[0].answer is None or searches[1].answer is None:
        raise StatsError("-", "四分位二分搜索未能收敛")

    q1 = int(searches[0].answer)
    q3 = int(searches[1].answer)
    iqr = q3 - q1
    num, den, real = threshold_pair(q1, q3)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    return CalculationResult(
        n=n,
        rank_q1=rank_q1,
        rank_q3=rank_q3,
        q1=q1,
        q3=q3,
        iqr=iqr,
        threshold_num=num,
        threshold_den=den,
        threshold_real=real,
        usage=[m.usage() for m in meters.values()],
        elapsed_ms=elapsed_ms,
    )
