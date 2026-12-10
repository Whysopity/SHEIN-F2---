"""D 方案参数敏感性 —— 必须带正式预测器。

对关键参数在前 N 天样本上做单因素扫描；其余数据处理、预测窗口、
业务约束与 run.py 正式 D 模型一致，只改被研究参数。
用法：
  python tools/sensitivity.py --test data --out results/validation --sample-days 3
"""
import argparse
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import pandas as pd  # noqa: E402

from f2common import load_transfer, load_routes, load_capacity  # noqa: E402
from dispatch.online_schedule import online_schedule  # noqa: E402
from forecaster import Forecaster  # noqa: E402
from run import make_predictor, make_arrival_predictor  # noqa: E402

GRID = [20, 60, 120]  # 扫描档（9 档 × 全参数代价过高）
BASE_TIME = pd.Timestamp("2026-01-01 00:00")


def run_one(groups, cap, std, cost, dT, params, fc=None):
    pred_fn = make_predictor(fc, dT, BASE_TIME) if fc is not None else None
    arr_fn = make_arrival_predictor(fc, BASE_TIME) if fc is not None else None
    trips, n_merge, gain, _, ext = online_schedule(
        groups, cap, std, cost, dT, params=params,
        predictor=pred_fn, arrival_predictor=arr_fn)
    total = 0.0
    for t in trips:
        o, d = t["origin"], t["dest"]
        route = t.get("route", [o, d])
        total += sum(cost[(p, q)] for p, q in zip(route[:-1], route[1:]))
    return total, len(trips), n_merge


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--history", default=None)
    ap.add_argument("--sample-days", type=int, default=3)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    T = load_transfer(a.test)
    std, cost = load_routes(a.test)
    cap = load_capacity(a.test)
    # 只取前 N 天做敏感性（不打乱时间序）；预测器仍用同一 Forecaster 逻辑，
    # 任一决策时刻只读该时刻之前数据，截断样本不改变因果性。
    cutoff = T.m.min() + a.sample_days * 1440
    T = T[T.m < cutoff].sort_values(["m", "file", "line"], kind="mergesort")
    groups = {k: list(zip(g.m, g.box_qty, g.file, g.line))
              for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])}
    fc = Forecaster(a.test, a.history)
    print(f"[sensitivity:D] 样本 {len(T):,} 行  {len(groups)} 组  "
          f"{a.sample_days} 天  predictor=on")

    base_params = dict(pool_late_frac=1.0 / 3.0, oc_coef=1.0,
                       min_wait_boxes=1, window_min=20,
                       min_b_arrival_boxes=1)
    sweeps = {
        "pool_late_frac": [0.0, 1.0 / 3.0, 0.5, 1.0],
        "oc_coef": [0.0, 0.5, 1.0, 2.0],
        "min_wait_boxes": [0, 1, 50, 200],
        "window_min": [10, 20, 40],
        "min_b_arrival_boxes": [1, 20, 50],
    }
    rows = []
    for dT in GRID:
        c0, t0, m0 = run_one(groups, cap, std, cost, dT, base_params, fc)
        rows.append(dict(param="baseline", value="-", delta_t=dT,
                         cost=c0, trips=t0, merges=m0, delta_vs_base=0.0))
        for pname, vals in sweeps.items():
            for v in vals:
                if v == base_params.get(pname):
                    continue
                if pname == "pool_late_frac" and abs(v - base_params[pname]) < 1e-9:
                    continue
                if pname == "oc_coef" and abs(v - base_params[pname]) < 1e-9:
                    continue
                p = dict(base_params)
                p[pname] = v
                c, t, m = run_one(groups, cap, std, cost, dT, p, fc)
                rows.append(dict(param=pname, value=v, delta_t=dT,
                                 cost=c, trips=t, merges=m,
                                 delta_vs_base=round(c - c0, 2)))
    out = pd.DataFrame(rows)
    out["scheme"] = "D_pred"
    out["sample_days"] = a.sample_days
    out.to_csv(os.path.join(a.out, "sensitivity.csv"), index=False)
    print(out.to_string())
    print("done ->", os.path.join(a.out, "sensitivity.csv"))


if __name__ == "__main__":
    main()
