"""不拼车方案参考程序（按赛题约束 1「不拼车方案」逐分钟模拟）。

用法：
  python tools/simulate_no_pool.py --test data --out out_nopool            # 10 档汇总 + 9 档分配明细
  python tools/simulate_no_pool.py --test data --out out_nopool --no-alloc # 只要汇总

规则：同线路、同类型的货按进入暂存先后装车，同一行可拆分；装满就发；装不满的，在最早一箱
进入暂存满 ΔT 分钟时发车（恰在该分钟进入暂存的货可以上车）；发车后剩余货物从其中最早一箱重新计时。
"""
import argparse
import collections
import os

import pandas as pd

from f2common import ALLOC_COLS, alloc_name, load_capacity, load_routes, load_transfer, to_str

DTS = list(range(0, 181, 20))


def simulate_line(rows, cap, dT):
    """rows: [(minute, boxes, file, line)] 已按 minute 排序。返回 [(depart_minute, [(file,line,boxes)])]"""
    q = collections.deque()  # [minute, boxes_left, file, line]
    trips = []
    i, n = 0, len(rows)
    total = 0
    t = rows[0][0] if rows else 0
    while i < n or q:
        if not q:
            t = rows[i][0]
        while i < n and rows[i][0] <= t:
            m, b, f, l = rows[i]
            q.append([m, b, f, l]); total += b; i += 1
        while total >= cap:
            trips.append((t, _take(q, cap))); total -= cap
        if q and t >= q[0][0] + dT:
            trips.append((t, _take(q, total))); total = 0
            continue
        if not q:
            continue
        nxt_arr = rows[i][0] if i < n else None
        due = q[0][0] + dT
        t = due if nxt_arr is None or due < nxt_arr else nxt_arr
    return trips


def _take(q, k):
    load = []
    while k > 0:
        h = q[0]
        x = min(k, h[1]); load.append((h[2], h[3], x)); h[1] -= x; k -= x
        if h[1] == 0:
            q.popleft()
    return load


def run(test_dir, out_dir, write_alloc=True):
    T = load_transfer(test_dir); std, cost = load_routes(test_dir); cap = load_capacity(test_dir)
    T = T.sort_values(["m", "file", "line"], kind="mergesort")
    groups = {k: list(zip(g.m, g.box_qty, g.file, g.line)) for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])}
    os.makedirs(out_dir, exist_ok=True)
    summary = []
    for dT in DTS:
        tot_cost = 0.0; ntrip = 0; ntail = 0; load_rate = 0.0; alloc = []
        for (o, d, c), rows in groups.items():
            cp = cap(o, c)
            for k, (dep, load) in enumerate(simulate_line(rows, cp, dT)):
                b = sum(x[2] for x in load)
                tot_cost += cost[(o, d)]; ntrip += 1; load_rate += b / cp; ntail += b < cp
                if write_alloc and dT > 0:
                    tid = f"N{dT:03d}-{o}-{d}-{c}-{k}"
                    for f, l, x in load:
                        alloc.append((dT, "no_pool", tid, f"{o}>{d}", o, dep, f, l, x))
        summary.append(dict(delta_t=dT, scheme="no_pool", total_cost=round(tot_cost, 2), trips=ntrip,
                            avg_load_rate=round(load_rate / ntrip, 4) if ntrip else 0, tail_trips=ntail))
        if alloc:
            A = pd.DataFrame(alloc, columns=["delta_t", "scheme", "trip_id", "route", "_o", "_m", "file", "line", "boxes"])
            A["depart_times"] = A["_o"].astype(str) + "@" + to_str(A["_m"].values).values
            A[ALLOC_COLS].to_csv(os.path.join(out_dir, alloc_name("no_pool", dT)), index=False)
        print(f"ΔT={dT:3d}  不拼车总成本 {tot_cost:,.0f}  车次 {ntrip:,}", flush=True)
    pd.DataFrame(summary).to_csv(os.path.join(out_dir, "summary_no_pool.csv"), index=False)
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True, help="数据目录（含 transfer_detail/、route.xlsx、full_load.xlsx）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-alloc", action="store_true")
    a = ap.parse_args()
    run(a.test, a.out, not a.no_alloc)
