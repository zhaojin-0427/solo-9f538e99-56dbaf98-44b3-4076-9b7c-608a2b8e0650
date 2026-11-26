#!/usr/bin/env bash
# 不起 Docker 时的本地三进程启动脚本（前台运行，Ctrl-C 一起退出）。
# 用法：pip install -r requirements.txt && bash scripts/dev_local.sh
set -u
cd "$(dirname "$0")/.."
export PYTHONPATH="$(pwd):${PYTHONPATH:-}"
mkdir -p data

export AGGREGATOR_URL="http://127.0.0.1:5000"
trap 'kill 0' EXIT

DB_PATH=data/station1.db PORT=5001 STATION_CODE=station1 STATION_NAME=维修站一 \
  AGGREGATOR_PUBLIC_URL=http://localhost:5000 \
  python3 -m app.station &

DB_PATH=data/station2.db PORT=5002 STATION_CODE=station2 STATION_NAME=维修站二 \
  AGGREGATOR_PUBLIC_URL=http://localhost:5000 \
  python3 -m app.station &

DB_PATH=data/aggregator.db PORT=5000 \
STATION1_CODE=station1 STATION1_NAME=维修站一 STATION1_URL=http://127.0.0.1:5001 \
STATION1_PUBLIC_URL=http://localhost:5001 \
STATION2_CODE=station2 STATION2_NAME=维修站二 STATION2_URL=http://127.0.0.1:5002 \
STATION2_PUBLIC_URL=http://localhost:5002 \
  python3 -m app.aggregator &

wait
