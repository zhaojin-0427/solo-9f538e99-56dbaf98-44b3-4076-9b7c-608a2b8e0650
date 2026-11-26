"""汇总端根启动器：python run_aggregator.py

环境变量见 docker-compose.yml 或 README。默认监听 5000。
"""
import os

from app.aggregator import app  # noqa: E402

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
