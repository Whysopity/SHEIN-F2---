"""逐车次分配明细校验程序：检查完整性、混装、容量、路线、时效，并按 route 表重算成本。

用法：
  python tools/check_allocation.py --test data --alloc out/alloc_pool_dt060.csv
  python tools/check_allocation.py --test data --dir out            # 校验目录下全部 alloc_*.csv

分配明细字段（每行 = 某趟车装了某一行明细的若干箱）：
  delta_t   ΔT 档位（分钟）
  scheme    no_pool / pool
  trip_id   车次编号（同一趟车各行相同）
  route     途经园区，用 > 连接，如 58>23 或 3>28>23（最后一个是目的园区）
  depart_times  各园区发车时间，用 | 连接，如 3@2026-08-01 08:00|28@2026-08-01 09:00（不含目的园区）
  file, line    明细标识：transfer_detail 文件名 + 行号（表头为第 1 行，数据从第 2 行开始）
  boxes     这趟车装了该行多少箱
"""
import argparse
import glob
import os
import re
import sys

import pandas as pd

from f2common import ALLOC_COLS, alloc_name, load_capacity, load_routes, load_transfer, to_min

DT_OK = set(range(0, 181, 20))


def check(test_dir, alloc_path, T=None, std=None, cost=None, cap=None, verbose=True):
    T = load_transfer(test_dir) if T is None else T
    if std is None:
        std, cost = load_routes(test_dir)
    cap = load_capacity(test_dir) if cap is None else cap
    A = pd.read_csv(alloc_path)
    errs = []
    name = os.path.basename(alloc_path)
    m = re.fullmatch(r"alloc_(no_pool|pool)_dt(\d{3})\.csv", name)
    if not m:
        errs.append("文件名须为 alloc_{no_pool|pool}_dt{三位ΔT}.csv，如 alloc_pool_dt060.csv")
    miss_cols = [c for c in ALLOC_COLS if c not in A.columns]
    if miss_cols:
        errs.append(f"缺少列 {miss_cols}")
    if len(A) == 0:
        errs.append("分配明细为空")
    if errs:
        return _fail(name, errs, verbose)
    nulls = {c: int(A[c].isna().sum()) for c in ALLOC_COLS if A[c].isna().any()}
    if nulls:
        errs.append(f"以下列存在空值（trip_id、route、depart_times 等不得为空）：{nulls}")
        return _fail(name, errs, verbose)
    A["boxes"] = pd.to_numeric(A["boxes"], errors="coerce")
    if A["boxes"].isna().any() or (A["boxes"] % 1 != 0).any():
        errs.append("boxes 须为正整数（整箱装车，不拆开单箱）")
        return _fail(name, errs, verbose)
    dts = A["delta_t"].unique()
    if len(dts) != 1:
        errs.append(f"一个文件只能有一档 ΔT，实际 {list(dts)}")
        return _fail(name, errs, verbose)
    dT = int(dts[0])
    if dT not in DT_OK:
        errs.append(f"ΔT 只能取 0、20、……、180，实际 {dT}")
    if dT != int(m.group(2)):
        errs.append(f"文件内 delta_t={dT} 与文件名中的档位 {int(m.group(2))} 不一致")
    if set(A["scheme"].unique()) != {m.group(1)}:
        errs.append(f"文件内 scheme={list(A['scheme'].unique())} 与文件名中的 {m.group(1)} 不一致")

    # 1 完整性：每行明细恰好分完
    key = T.set_index(["file", "line"])
    got = A.groupby(["file", "line"]).boxes.sum()
    unknown = got.index.difference(key.index)
    if len(unknown):
        errs.append(f"有 {len(unknown)} 个明细标识不在输入数据里，如 {list(unknown[:3])}")
    need = key.box_qty
    diff = need.reindex(need.index.union(got.index)).fillna(0) - got.reindex(need.index.union(got.index)).fillna(0)
    bad = diff[diff != 0]
    if len(bad):
        errs.append(f"有 {len(bad)} 行明细分配箱数与原始箱数不符（少分 {int(bad[bad > 0].sum())} 箱，多分 {int(-bad[bad < 0].sum())} 箱）")
    if (A.boxes <= 0).any():
        errs.append("存在装载箱数 ≤ 0 的记录")

    J = A.join(key[["origin_park_id", "dest_park_id", "cls", "m"]], on=["file", "line"], how="inner")
    total_cost = 0.0; ntrip = 0; ntail = 0; lr = 0.0
    for tid, g in J.groupby("trip_id", sort=False):
        r0 = g.iloc[0]
        parks = [int(x) for x in str(r0.route).split(">")]
        deps = {}
        for part in str(r0.depart_times).split("|"):
            p, ts = part.split("@"); deps[int(p)] = int(to_min(pd.Series([ts])).iloc[0])
        if (g.route != r0.route).any() or (g.depart_times != r0.depart_times).any():
            errs.append(f"{tid}: 同一车次各行的路线或发车时间不一致"); continue
        legs = list(zip(parks[:-1], parks[1:]))
        miss = [l for l in legs if l not in std]
        if miss:
            errs.append(f"{tid}: 线路 {miss} 不在 route 表中"); continue
        if set(deps) != set(parks[:-1]):
            errs.append(f"{tid}: 发车时间须覆盖除目的园区外的每个途经园区"); continue
        for k in range(1, len(parks) - 1):
            if deps[parks[k]] != deps[parks[k - 1]] + std[(parks[k - 1], parks[k])]:
                errs.append(f"{tid}: 在 {parks[k]} 的发车时间应为上一园区发车时间 + 该段标准耗时"); break
        dest = parks[-1]
        arrive = deps[parks[-2]] + std[(parks[-2], dest)]
        if g.cls.nunique() != 1:
            errs.append(f"{tid}: 混装了不同类型的货物")
        if (g.dest_park_id != dest).any():
            errs.append(f"{tid}: 装了目的园区不是 {dest} 的货")
        if not g.origin_park_id.isin(parks[:-1]).all():
            errs.append(f"{tid}: 装了出发园区不在途经园区里的货")
        o_dep = g.origin_park_id.map(deps)
        if (g.m > o_dep).any():
            errs.append(f"{tid}: 有货物在车辆发车后才进入暂存")
        deadline = g.m + dT + [std[(o, d)] for o, d in zip(g.origin_park_id, g.dest_park_id)]
        if (arrive > deadline).any():
            errs.append(f"{tid}: 有 {int((arrive > deadline).sum())} 行货物超时")
        c = cap(parks[0], r0.cls)
        load = int(g.boxes.sum())
        if load > c:
            errs.append(f"{tid}: 装载 {load} 箱，超过满载 {c} 箱")
        total_cost += sum(cost[l] for l in legs); ntrip += 1; lr += load / c; ntail += load < c
    if J.boxes.sum() != A.boxes.sum() or len(J) != len(A):
        errs.append("有分配行没有进入逐车检查（明细标识不在输入数据里）")
    res = dict(file=os.path.basename(alloc_path), delta_t=dT, scheme=str(A.scheme.iloc[0]), passed=not errs,
               total_cost=round(total_cost, 2), trips=ntrip, tail_trips=ntail,
               avg_load_rate=round(lr / ntrip, 4) if ntrip else 0, errors=len(errs))
    if verbose:
        print(f"{res['file']}: {'通过' if res['passed'] else '不通过'}  重算成本 {total_cost:,.0f}  车次 {ntrip:,}")
        for e in errs[:20]:
            print("  -", e)
        if len(errs) > 20:
            print(f"  ……共 {len(errs)} 条问题")
    return res


def _fail(name, errs, verbose):
    if verbose:
        print(f"{name}: 不通过")
        for e in errs[:20]:
            print("  -", e)
    return dict(file=name, delta_t=-1, scheme="", passed=False, total_cost=0.0, trips=0, tail_trips=0,
                avg_load_rate=0, errors=len(errs))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--alloc"); g.add_argument("--dir")
    ap.add_argument("--allow-partial", action="store_true", help="开发自查用：不要求 --dir 下齐全 9 档拼车明细")
    a = ap.parse_args()
    T = load_transfer(a.test); std, cost = load_routes(a.test); cap = load_capacity(a.test)
    files = [a.alloc] if a.alloc else sorted(glob.glob(os.path.join(a.dir, "alloc_*.csv")))
    if not files:
        print("没有找到 alloc_*.csv，不通过"); sys.exit(1)
    if a.dir and not a.allow_partial:
        lack = [alloc_name("pool", d) for d in range(20, 181, 20) if not os.path.exists(os.path.join(a.dir, alloc_name("pool", d)))]
        if lack:
            print("缺少拼车明细：", ", ".join(lack), "\n不通过（开发自查可加 --allow-partial）"); sys.exit(1)
    out = [check(a.test, f, T, std, cost, cap) for f in files]
    if a.dir:
        pd.DataFrame(out).to_csv(os.path.join(a.dir, "check_result.csv"), index=False)
    sys.exit(0 if all(r["passed"] for r in out) else 1)
