"""预测准确度评价 —— 题目 WMAPE 口径 + 未知预测隔离。

WMAPE = Σ|预测箱数 − 实际箱数| ÷ Σ实际箱数（仅 valid 样本）。
未知预测（无历史/无依据）不计入 MAE/RMSE/WMAPE，单独统计占比与线路覆盖率。
A 端 = pred_type boxes / fill_prob；B 端 = available_at_arrival。
"""
import argparse
import bisect
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from f2common import load_transfer  # noqa: E402

BASE = pd.Timestamp("2026-01-01 00:00")


def _min(s):
    return int((pd.Timestamp(s) - BASE).total_seconds() // 60)


def _is_unknown(row):
    status = str(getattr(row, "prediction_status", "") or "").strip().lower()
    if status == "unknown":
        return True
    if str(getattr(row, "method", "") or "") == "none":
        return True
    p = getattr(row, "pred_boxes", None)
    if p is None:
        return True
    try:
        return not np.isfinite(float(p))
    except (TypeError, ValueError):
        return True


def evaluate(data_dir, forecast_csv, out_dir):
    T = load_transfer(data_dir)
    os.makedirs(out_dir, exist_ok=True)

    series = {}
    for (o, d, cls), g in T.groupby(["origin_park_id", "dest_park_id", "cls"]):
        mm = g.m.to_numpy()
        qq = g.box_qty.to_numpy()
        order = mm.argsort()
        series[(int(o), int(d), cls)] = (mm[order], np.concatenate([[0], np.cumsum(qq[order])]))

    del T
    scopes = ("pred_type", "delta_t", "goods_class", "route")
    totals = {("overall", "all"): np.zeros(5)}
    eval_path = os.path.join(out_dir, "forecast_eval.csv")
    first_batch = True
    for F in pd.read_csv(forecast_csv, chunksize=20000):
        recs = []
        for r in F.itertuples(index=False):
            o, d = str(r.route).split(">")
            key = (int(o), int(d), r.goods_class)
            ws, we = _min(r.window_start), _min(r.window_end)
            increment = 0
            if key in series:
                s, cum = series[key]
                lo = bisect.bisect_left(s, ws)
                hi = bisect.bisect_left(s, we)
                increment = int(cum[hi] - cum[lo])
            unknown = _is_unknown(r)
            pred = np.nan if unknown else float(r.pred_boxes)
            ptype = getattr(r, "pred_type", "boxes")
            # P0-1 口径统一：B 端 available_at_arrival 预测的是「到车累计可供货量」
            # = current_staged + 窗口内真实新增。实际值必须同口径，
            # 不得把累计总量(80)与窗口增量(30)直接比较。
            cur_staged = 0
            try:
                cs = getattr(r, "current_staged", "")
                if cs != "" and cs is not None and str(cs) != "nan":
                    cur_staged = int(float(cs))
            except (TypeError, ValueError):
                cur_staged = 0
            if ptype == "available_at_arrival":
                actual = cur_staged + increment
            else:
                actual = increment
            recs.append(dict(
                pred=pred, actual=actual, unknown=unknown,
                abserr=(abs(pred - actual) if not unknown else np.nan),
                sqerr=((pred - actual) ** 2 if not unknown else np.nan),
                pred_type=ptype, route=r.route, goods_class=r.goods_class,
                delta_t=getattr(r, "delta_t", ""),
                current_staged=cur_staged, increment=increment,
            ))
    
        E = pd.DataFrame(recs, columns=[
            "pred", "actual", "unknown", "abserr", "sqerr", *scopes,
            "current_staged", "increment",
        ])
        F["actual"] = E.actual.to_numpy()
        F["abserr"] = E.abserr.to_numpy()
        F["prediction_status"] = np.where(E.unknown.to_numpy(dtype=bool), "unknown", "valid")
        F.to_csv(eval_path, mode="w" if first_batch else "a", header=first_batch, index=False)
        first_batch = False
        if E.empty:
            continue
        E["valid"] = ~E.unknown
        E["actual"] = E.actual.where(E.valid)
        fields = ["valid", "actual", "abserr", "sqerr"]
        totals[("overall", "all")] += [len(E), *E[fields].sum()]
        for scope in scopes:
            group = E.groupby(scope)
            sums = group[fields].sum()
            sums.insert(0, "total", group.size())
            for key, values in sums.iterrows():
                group_key = (scope, key)
                if group_key not in totals:
                    totals[group_key] = np.zeros(5)
                totals[group_key] += values.to_numpy()

    metric_rows = []
    for (scope, key), (total, valid, actual, abs_error, sq_error) in totals.items():
        metric_rows.append(dict(
            scope=scope, key=key, calls=int(valid), total=int(total),
            unknown=int(total - valid), coverage=round(valid / total, 6) if total else "",
            mae=round(abs_error / valid, 4) if valid else "",
            rmse=round(np.sqrt(sq_error / valid), 4) if valid else "",
            wmape=round(abs_error / actual, 6) if actual > 0 else "",
        ))
    pd.DataFrame(metric_rows).to_csv(os.path.join(out_dir, "forecast_metrics.csv"), index=False)

    total, valid, actual, abs_error, sq_error = totals[("overall", "all")]
    wmape = abs_error / actual if actual > 0 else float("nan")
    mae = abs_error / valid if valid else float("nan")
    rmse = np.sqrt(sq_error / valid) if valid else float("nan")
    coverage = valid / total if total else float("nan")
    summary = (
        f"WMAPE={wmape:.6f}\nMAE={mae:.2f}\nRMSE={rmse:.2f}\n"
        f"valid={int(valid)}\nunknown={int(total-valid)}\ncoverage={coverage:.6f}\n"
    )
    print(summary, end="")
    with open(os.path.join(out_dir, "wmape_summary.txt"), "w", encoding="utf-8") as fo:
        fo.write(summary)
    return wmape


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True)
    ap.add_argument("--forecast", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    evaluate(a.test, a.forecast, a.out)
