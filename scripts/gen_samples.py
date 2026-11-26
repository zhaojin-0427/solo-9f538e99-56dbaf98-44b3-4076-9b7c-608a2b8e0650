"""生成两份确定性的示例 CSV（含少量明显超长停机），便于手工/演示核对。

用法：python scripts/gen_samples.py
"""
import csv
import os
import random

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "samples")


def gen(path: str, prefix: str, n: int, seed: int, outliers: list[int]):
    rnd = random.Random(seed)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["工单号", "停机分钟"])
        for i in range(1, n + 1):
            # 常见停机：5~120 / 121~240 / 241~720 三档
            bucket = rnd.random()
            if bucket < 0.70:
                m = rnd.randint(5, 120)
            elif bucket < 0.92:
                m = rnd.randint(121, 240)
            else:
                m = rnd.randint(241, 720)
            w.writerow([f"{prefix}202611{i:04d}", m])
        for j, m in enumerate(outliers, start=1):
            w.writerow([f"{prefix}LATE{j:03d}", m])
    print("wrote", path)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    gen(os.path.join(OUT, "station1.csv"), "W1", 118, 101,
        [1500, 2880, 10080])
    gen(os.path.join(OUT, "station2.csv"), "W2", 128, 202,
        [1620, 4320])
