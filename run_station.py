"""维修站根启动器：python run_station.py

所需环境变量（均有本地默认值）：
  PORT             监听端口，默认 5001
  STATION_CODE     站点代号，默认 station1
  STATION_NAME     站点名称
  DB_PATH          SQLite 路径，默认 data/<code>.db
  AGGREGATOR_URL   汇总端内网地址，默认 http://127.0.0.1:5000
"""
import os

from app.station import app  # noqa: E402

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5001"))
    app.run(host="0.0.0.0", port=port, threaded=True)
