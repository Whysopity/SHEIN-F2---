"""D 方案端到端冒烟：真 Forecaster + pred 模式跑 mini 数据。"""
import os
import shutil
import sys

import pandas as pd

sys.path.insert(0, ".")
sys.path.insert(0, "tools")
BASE = pd.Timestamp("2026-08-01")

# ---- mini 数据 ----
d = "work/_e2e/data"
shutil.rmtree("work/_e2e", ignore_errors=True)
os.makedirs(os.path.join(d, "transfer_detail"))
os.makedirs(os.path.join(d, "upstream_detail"))
rows, ups = [], []
for day in range(6):
    for m in (0, 30, 60):
        rows.append(dict(staging_time=BASE + pd.Timedelta(days=day, minutes=m),
                         goods_tp=1, goods_sub_tp=3, rbc_mode=0,
                         origin_park_id=1, dest_park_id=9, box_qty=80))
        rows.append(dict(staging_time=BASE + pd.Timedelta(days=day, minutes=m),
                         goods_tp=1, goods_sub_tp=3, rbc_mode=0,
                         origin_park_id=2, dest_park_id=9, box_qty=60))
        ups.append(dict(complete_time=BASE + pd.Timedelta(days=day, minutes=m),
                        goods_tp=1, goods_sub_tp=3, rbc_mode=0,
                        origin_park_id=2, box_qty=150))
pd.DataFrame(rows).to_csv(os.path.join(d, "transfer_detail", "t1.csv"), index=False)
pd.DataFrame(ups).to_csv(os.path.join(d, "upstream_detail", "u1.csv"), index=False)
pd.DataFrame([[1, 9, 20, 100], [2, 9, 20, 100], [1, 2, 10, 50]],
             columns=["origin_park_id", "dest_park_id", "std_minutes", "trip_cost"]
             ).to_excel(os.path.join(d, "route.xlsx"), index=False)
pd.DataFrame([[1, 3, 0, 720]],
             columns=["goods_tp", "goods_sub_tp", "rbc_mode", "full_box_qty"]
             ).to_excel(os.path.join(d, "full_load.xlsx"), index=False)

from forecaster import Forecaster
from run import run_mine

# 1) predict_available_at_arrival 三层
fc = Forecaster(d)
ft = BASE + pd.Timedelta(days=4, minutes=0)
ta = BASE + pd.Timedelta(days=4, minutes=30)
res = fc.predict_available_at_arrival(2, 9, "repl", ta, ft, current_staged=50)
tot, layers = int(res.total), res.layers
print("layers:", layers, "total:", tot, "status:", res.status)
assert layers["current_staged"] == 50
assert layers["future_new"] == max(0, layers["seasonal_total"] - layers["in_transit"])
print("PASS: layered B-arrival prediction")

# 2) pred 模式端到端（base_time 不传，用分钟号基准 2026-01-01）
out = "work/_e2e/out"
summary = run_mine(d, out, mode="pred", write_detail=True)
print("summary rows:", len(summary))
for r in summary[:2]:
    print(" ", {k: r[k] for k in ("delta_t", "total_cost", "trips")})
assert os.path.exists(os.path.join(out, "forecast.csv"))
Fc = pd.read_csv(os.path.join(out, "forecast.csv"))
print("forecast cols:", list(Fc.columns), "rows:", len(Fc))
assert "forecast_time" in Fc.columns
assert Fc["forecast_time"].notna().all()
# 窗口时间戳应落在数据期（2026-08），不能漂移
first_ws = str(Fc["window_start"].iloc[0])
assert first_ws.startswith("2026-08"), first_ws
print("first window:", first_ws, "->", Fc["window_end"].iloc[0])
print("PASS: e2e pred mode ->", out)
print("ALL E2E PASS")
