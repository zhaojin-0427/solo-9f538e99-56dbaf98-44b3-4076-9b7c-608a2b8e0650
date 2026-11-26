# 两维修站长停机复核阈值系统（Flask）

两个相互独立的维修站 + 一个汇总核算端。各站用自己的 SQLite 库存放本月工单，
上传非空 CSV（本站唯一工单号 + `0～65535` 的整数停机分钟），重报整表换版；
汇总页选择两站的报送版，**经 HTTP 只取版号与闭区间计数**，用合并排序口径的
四分位数计算复核阈值并出报告；站点再凭报告号回汇总端核验版本与阈值，
版本不符时只提示重算。

## 1. 服务与地址（docker compose）

| 服务 | 说明 | 宿主机地址 | 容器内地址 |
|---|---|---|---|
| `aggregator` | 汇总核算端 + 报告 | <http://localhost:5000> | `http://aggregator:5000` |
| `station1` | 维修站一操作页 + 独立库 | <http://localhost:5001> | `http://station1:5000` |
| `station2` | 维修站二操作页 + 独立库 | <http://localhost:5002> | `http://station2:5000` |

三服务共用一个镜像 `repair-threshold:latest`，数据落在三个独立命名卷
（`station1-data` / `station2-data` / `aggregator-data` 的 `/data/*.db`）。

```bash
docker compose up --build -d
# 打开 http://localhost:5001 与 http://localhost:5002 分别上传
# 打开 http://localhost:5000 选择两站报送版并核算
docker compose logs -f
docker compose down          # 停服务，保留数据卷
docker compose down -v       # 连数据一起清空
```

仓库自带两份可直接试的样本（UTF-8 BOM、含表头与离群超长单）：

```
samples/station1.csv   121 行
samples/station2.csv   130 行
```

## 2. 不走 Docker 的本地运行

```bash
python3 -m pip install -r requirements.txt   # Flask
bash scripts/dev_local.sh                    # 同时起 5000/5001/5002
```

或分别启动（也可用根目录包装脚本 `python run_station.py` / `python run_aggregator.py`）：

```bash
DB_PATH=data/station1.db PORT=5001 STATION_CODE=station1 \
  AGGREGATOR_URL=http://127.0.0.1:5000 \
  python3 -m app.station
DB_PATH=data/station2.db PORT=5002 STATION_CODE=station2 \
  AGGREGATOR_URL=http://127.0.0.1:5000 \
  python3 -m app.station
DB_PATH=data/aggregator.db PORT=5000 \
  STATION1_URL=http://127.0.0.1:5001 STATION2_URL=http://127.0.0.1:5002 \
  python3 -m app.aggregator
```

## 3. 业务规则与实现要点

### 3.1 CSV 与整表换版（`app/csv_import.py`、`app/db.py`）

- 非空文件且至少一行工单；每行严格两列：工单号、停机分钟。
- 分钟必须是 `0～65535` 的整数（拒绝小数、非数字、越界、负数）。
- 工单号本文件内必须唯一；空工单号、列数错误逐行报错（最多展开 50 条）。
- 自动跳过“第二列不是整数”的首个非空行作为表头；兼容 UTF-8(BOM) 与 GB18030/GBK。
- **整单校验通过后**才在一个事务里写新版 `versions` + 全部 `orders`；
  任何错误都不会改动当前版本。
- 每次成功上传生成自增版号，当前版 = 最大版号；旧版作为不可变快照保留，
  供“汇总始终读所选版”和报告版本核验使用。SQLite 开启 WAL，
  核算读旧版时重报写入不被阻塞。

### 3.2 四分位与阈值（`app/stats.py`）

两站所选版合计 `n` 笔，升序后（1 基位置）：

- 下四分位 Q1 = 第 `⌈n/4⌉ = (n+3)//4` 项；
- 上四分位 Q3 = 第 `⌈3n/4⌉ = (3n+3)//4` 项；
- 复核阈值 `T = Q3 + 1.5·(Q3−Q1) = (5·Q3−3·Q1)/2`。

阈值以精确分数 `threshold_num/threshold_den`（分母恒为 2）入库和传输，
站点筛单用整数交叉相乘 `minutes * 2 > threshold_num`，严格“超过”且无浮点误差。

### 3.3 为什么请求/计数项远低于上限

站点统计接口只给“某版的总数 + 若干闭区间计数”，没有任何工单明细。
值域只有 `0..65535` 共 `65536 = 2^16` 个整数，因此用累计计数
`F(x)=#{minutes≤x}` 对两个次序统计量分别做下界二分：

1. 每站 1 次请求取该版总数（总数计 1 个计数项）；
2. Q1、Q3 二分各最多 16 轮；同一轮两个探测上界合并为 **1 个 HTTP 请求**
   （上界相同自动去重），查询区间为 `[0, mid]`，可一次带多个 `r=lo-hi`。

最坏用量（每站每次核算）：

| 口径 | 最坏值 | 任务上限 |
|---|---:|---:|
| HTTP 统计请求 `1 + 16` | **17** | 33 |
| 把合并区间逐个算作统计：`1 + 16×2` | **33** | 33 |
| 接收计数项（每个响应的 `total` 也算 1 项）`1 + 16×(1+2)` | **49** | 768 |

报告页和报告 JSON 都列出每站的实际 HTTP 请求数、区间统计次数、
接收计数项数、版本、耗时及是否满足限额。

### 3.4 锁版与“核算中重报”

- 汇总页表单提交两站整数版号；核算中对每一站的每次 `/api/stats`
  都显式带同一个 `version`，站点 SQL 用 `WHERE version_id=?` 读不可变快照，
  并在响应里回传 `version`，汇总端核对不一致即判该站统计失败。
- 因此核算期间站点照常接收重报（写新的当前版），不影响进行中的核算。
- 任一站网络错误、超时、非 200、版号不存在、报文不符，都会抛 `StatsError`，
  汇总端闪错并跳回核算区，**不写 reports 表、不产生报告号**。

### 3.5 站点凭报告号查单与版本不符

- 站点服务端回调汇总端
  `GET /api/reports/<报告号>?station=<本站代号>`，取得阈值与该站在报告中的版本。
- 本站当前版 == 报告所列版：用该版查出严格超阈工单，按分钟降序展示。
- 不一致（包括“文件内容相同但重新上传导致版号 +1”）：页面查询区只显示
  “版本不符……请重算”，不返回/渲染任何工单；JSON API 返回 `409 version_mismatch`。
- 报告号不存在：页面提示“查无此报告”，JSON 返回 `404`；
  汇总端不可达：提示核验失败，不会误判为版本不符。

## 4. 主要 HTTP 接口

站点（以 5001 为例）：

```text
GET  /                                  操作页（上传/版本/凭报告号查单）
POST /upload                            表单上传（字段 csv_file/file 均可），PRG
POST /api/upload                        同上的 JSON 版（201/422）
GET  /api/versions                      版本列表与 current_version
GET  /api/stats?version=1               该版总数
GET  /api/stats?version=1&r=0-9         闭区间计数（可重复 r=，也支持 &lo=&hi=）
GET  /api/orders?version=current        当前/指定版全部工单（便于核对）
GET  /api/my-flagged?report_no=...      凭报告号查超阈单（一致 200 / 不符 409 / 无报告 404）
GET  /healthz
```

汇总端：

```text
GET  /                                            选版 + 历史报告
POST /calculate  (form: station1_version, station2_version)
                 也接受 JSON 与 version1/v1 等常见字段别名；
                 浏览器 302 到 /reports/<号>，JSON 客户端 201 返回报告
GET  /reports/<report_no> （/report/<号> 别名）    报告页
GET  /api/reports/<report_no>[?station=station1]  报告 JSON / 站点视角
GET  /healthz
```

命令行快速走一遍：

```bash
curl -F "csv_file=@samples/station1.csv" http://localhost:5001/upload
curl -F "csv_file=@samples/station2.csv" http://localhost:5002/upload
curl -X POST http://localhost:5000/calculate \
  -H 'Content-Type: application/json' -H 'Accept: application/json' \
  -d '{"station1_version":1,"station2_version":1}'
curl "http://localhost:5001/api/my-flagged?report_no=<上一步报告号>"
```

## 5. 实测结果（交付前在本工作区真实运行）

本沙箱没有 Docker/Podman 守护进程，无法在此执行 `docker compose up`；
改用**与 compose 完全相同的环境变量和 `python -m app.station|app.aggregator`
入口**启动真实 HTTP 服务做了全链路实测。另用 PyYAML 解析校验了
`docker-compose.yml` 语法与服务/端口/卷/健康检查配置。

自动化核对共 **109 项断言全部通过**：

- `tests/check_units.py`：**33** 项。CSV 各合法/非法分支；300 组随机双站数据
  + 5000 级大样本与独立朴素排序对拍 Q1/Q3/阈值全部一致；用量上限；快照锁版。
- `pytest -q tests/test_system.py`：**17 passed**（校验、随机对拍、Flask 层、
  假 HTTP 传输下的成功核算与停站无报告）。
- `tests/e2e_run.py`：真实子进程 + 真实 HTTP，**59** 项全过，覆盖上传校验、
  统计 API、核算对拍、用量、两站查单、版本不符 409、同内容重报仍判不符、
  停站后“统计失败且报告数不增加”。

样本数据的一次真实核算：

```text
n=251  rank_Q1=63 -> Q1=49   rank_Q3=189 -> Q3=152
IQR=103  阈值 = 152 + 1.5*103 = 306.5  (613/2)
与直接排序两份 CSV 的独立 oracle 完全一致
每站实际：17 个 HTTP 请求 / 24 次区间统计(含取总数) / 40 个接收计数项
两站合计 34 请求、80 计数项、约 114 ms
站一 9 笔超阈（含 10080/2880/1500），站二 11 笔（含 4320/1620）
```

“核算中重报”交错实测（专用栈给站一统计接口加 `STATS_DELAY_MS=400` 放大窗口）：

```text
核算总耗时约 6.97s；在启动 1.5s 后确认核算线程仍在运行时发起重报（0.02s 完成，v1→v2）
报告仍锁定 station1=v1，Q1/Q3/阈值与旧版 A+B 的 oracle 一致，
且与新版 A2+B 的 oracle 不同（证明断言有效）；
核算后凭该报告查站一得到 409（current=2, report=1）。
```

## 6. 目录与设计约束

```text
app/
  csv_import.py     CSV 解码/校验
  db.py             两站 schema、换版写入、区间计数、超阈查询、报告持久化
  stats.py          次序秩、精确阈值、HTTP 传输、计量、二分核算
  station.py        站点 Flask 应用/页面/API
  aggregator.py     汇总 Flask 应用/页面/API
  templates/        中文操作页与报告页
  static/style.css
tests/              三套核对脚本（见上）
samples/            示例 CSV；scripts/gen_samples.py 可再生成
docker-compose.yml / Dockerfile / requirements.txt
```

约束遵守：汇总端不接触工单明细；每站独立 SQLite；所选版不可变；
失败不出报告；报告含实际用量与两站版本；不符版本只提示重算。

## 7. 已知缺项 / 说明

1. **未能在本机构建/启动 Docker**：沙箱内没有 `docker` CLI、守护进程套接字或
   Podman，因此 `docker compose up --build` 未被实际执行；Dockerfile 仅
   `pip install -r requirements.txt`（Flask）并复制 `app/`，compose 已做
   YAML 静态校验，入口均按上述等价方式实跑通过。首次构建需联网拉取
   `python:3.12-slim` 与 Flask 包。
2. 使用 Flask 自带多线程开发服务器（已显式 `threaded=True`），适合本任务的
   内网/演示规模；如需生产化可在 Dockerfile 换 gunicorn（多 worker 共享同一
   SQLite 卷与 WAL，不影响正确性）。
3. 没有做登录鉴权（任务未要求）；报告号是“知道即可查”的能力凭证，
   如需公网暴露建议加反向代理与鉴权。
4. “本月”以上传时服务器月份打标（`versions.month`），未做跨月查询/清理；
   历史版本会保留以支持锁版核算与报告核验，长期运行需要定期归档策略。
