"""提交代码入口模板（可自由修改实现，但请保持命令行参数和输出文件名不变）。

统一运行方式：
  python run.py --test <数据目录> --out <输出目录> [--history <历史数据目录>]

- 数据目录结构与资料包 data/ 相同（transfer_detail/、upstream_detail/、route.xlsx、full_load.xlsx）。
- 只需为 --test 目录中的货物排车；--history（可选）中的数据可以任意使用。
- 在时刻 t 的预测和决策，只能使用 t 及之前（按分钟）进入暂存 / 完成作业的数据。

须输出到 --out：
  summary.csv                        10 档 × 2 个方案的汇总指标（见 tools/README.md）
  alloc_no_pool_dtXXX.csv            不拼车方案逐车次分配明细，ΔT=20—180 共 9 份（可直接调用 tools/simulate_no_pool.py）
  alloc_pool_dtXXX.csv               你的拼车方案逐车次分配明细，ΔT=20—180 共 9 份
  forecast_dtXXX.csv 或 forecast.csv 拼车决策实际用到的货量预测明细

本模板只演示「拼车方案 = 不拼车」的最简实现，可以直接运行，用来检查环境和输出格式。
"""
import argparse
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
import pandas as pd  # noqa: E402

import simulate_no_pool  # noqa: E402
from f2common import alloc_name  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", default=None, help="可选：历史数据目录（方案用到历史时使用）")
    ap.add_argument("--test", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    # 1) 不拼车方案（参考实现）
    summary = simulate_no_pool.run(a.test, a.out, write_alloc=True)

    # 2) 拼车方案 —— 在这里替换成你的策略。模板里直接复制不拼车结果。
    pool = []
    for row in summary:
        r = dict(row); r["scheme"] = "pool"; r["wmape"] = ""; pool.append(r)
        if r["delta_t"] > 0:
            src = os.path.join(a.out, alloc_name("no_pool", r["delta_t"]))
            A = pd.read_csv(src); A["scheme"] = "pool"
            A.to_csv(os.path.join(a.out, alloc_name("pool", r["delta_t"])), index=False)

    # 3) 汇总
    S = pd.DataFrame([dict(r, wmape="") for r in summary] + pool)
    S.to_csv(os.path.join(a.out, "summary.csv"), index=False)
    os.remove(os.path.join(a.out, "summary_no_pool.csv"))

    # 4) 预测明细（模板没有做预测，输出空表头）
    pd.DataFrame(columns=["delta_t", "forecast_time", "route", "goods_class", "window_start", "window_end", "pred_boxes"]).to_csv(
        os.path.join(a.out, "forecast.csv"), index=False)
    print("done ->", a.out)


if __name__ == "__main__":
    main()
