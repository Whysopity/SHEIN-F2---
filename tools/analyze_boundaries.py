"""开放题补充量化分析工具（非拼车替代方案、有效边界与禁拼规则、放宽约束上限测算）。

用法：
  python tools/analyze_boundaries.py --test data --out work/boundary_analysis

全部基于官方数据与规则测算，放宽约束结果单独输出，不混入官方成本。
"""
import argparse
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)

from f2common import load_capacity, load_routes, load_transfer  # noqa: E402
from dispatch import policy  # noqa: E402


def _direct_metrics(groups, cap, cost, dt_map, default_dt=60):
    """按线路×货类指定不同 ΔT 计算总成本、总车次、尾车与加权平均等货时间。"""
    total_cost = 0.0
    total_trips = 0
    tail_trips = 0
    box_wait_sum = 0.0
    total_boxes = 0
    for (o, d, cls), rows in groups.items():
        c = cap(o, cls)
        dt = dt_map.get((o, d, cls), default_dt)
        m_map = {}
        for m, b, f, ln in rows:
            m_map[(f, ln)] = m
        for dep, loads in policy.simulate_one_group(rows, c, dt):
            bx = sum(x[2] for x in loads)
            total_cost += cost[(o, d)]
            total_trips += 1
            tail_trips += int(bx < c)
            total_boxes += bx
            for f, ln, b in loads:
                box_wait_sum += b * (dep - m_map[(f, ln)])
    avg_wait = box_wait_sum / total_boxes if total_boxes else 0.0
    return dict(
        total_cost=round(total_cost, 2),
        trips=total_trips,
        tail_trips=tail_trips,
        avg_box_wait_min=round(avg_wait, 2),
    )


def analyze_non_pool_and_boundaries(T, groups, cap, std, cost, out_dir):
    """1) 差异化 ΔT（非拼车替代方案）；2) 静态拼车边界与禁拼清单。"""
    # --- A. 差异化 ΔT vs 统一 ΔT=60 ---
    base60 = _direct_metrics(groups, cap, cost, {}, default_dt=60)
    # 计算各线路×货类在 ΔT=60 下的箱均尾车浪费（用于区分稀疏高浪费 vs 密集低浪费）
    dt_diff = {}
    line_stats = []
    for (o, d, cls), rows in groups.items():
        c = cap(o, cls)
        trips60 = policy.simulate_one_group(rows, c, 60)
        n_trip = len(trips60)
        n_tail = sum(1 for _, ld in trips60 if sum(x[2] for x in ld) < c)
        tail_rate = n_tail / n_trip if n_trip else 0.0
        boxes = sum(r[1] for r in rows)
        # 规则：高尾车率稀疏线（tail_rate >= 0.7）放宽到 120，高密低尾车线（tail_rate <= 0.3）收紧到 40
        if tail_rate >= 0.7:
            dt_val = 120
        elif tail_rate <= 0.3:
            dt_val = 40
        else:
            dt_val = 60
        dt_diff[(o, d, cls)] = dt_val
        line_stats.append(dict(
            origin=o, dest=d, cls=cls, boxes=boxes,
            trips_dt60=n_trip, tail_dt60=n_tail,
            tail_rate_dt60=round(tail_rate, 4),
            trip_cost=cost[(o, d)], std_min=std[(o, d)],
            assigned_dt=dt_val,
        ))
    diff_res = _direct_metrics(groups, cap, cost, dt_diff, default_dt=60)

    alt_df = pd.DataFrame([
        dict(scheme="uniform_dt60_direct", **base60),
        dict(scheme="differentiated_dt_40_60_120", **diff_res),
    ])
    alt_df.to_csv(os.path.join(out_dir, "non_pool_alternatives.csv"), index=False)

    # --- B. 有效/禁拼边界统计 ---
    parks = sorted({p for pair in cost for p in pair})
    pair_rows = []
    for (o, d), c_od in cost.items():
        s_od = std[(o, d)]
        best_save = 0.0
        best_via = None
        min_extra = None
        for b in parks:
            if b in (o, d) or (o, b) not in cost or (b, d) not in cost:
                continue
            save = c_od - cost[(o, b)]
            if save > 0:
                extra = std[(o, b)] + std[(b, d)] - s_od
                if save > best_save:
                    best_save, best_via, min_extra = save, b, extra
        pair_rows.append(dict(
            origin=o, dest=d, direct_cost=c_od, direct_std=s_od,
            has_positive_save_via=(best_via is not None),
            best_via=best_via, max_save=best_save, best_via_extra_min=min_extra,
        ))
    pd.DataFrame(pair_rows).to_csv(os.path.join(out_dir, "route_pool_boundary.csv"), index=False)
    pd.DataFrame(line_stats).to_csv(os.path.join(out_dir, "line_tail_profile.csv"), index=False)
    return alt_df


def analyze_relaxed_upper_bounds(T, groups, cap, std, cost, out_dir, dT=60):
    """单独测算三类放宽约束的理论成本空间（非官方口径，仅作边界与落地参考）：
    1) 放宽跨类混装（同 OD 不同货类可拼车，容量按 min(cap_i) 或 600）
    2) 放宽允许使用小型车（载重半车、单趟费用按 0.65 倍计）
    3) 放宽途经园区等待（中转合拼可容忍额外停靠松弛，估算静态理论下界）
    """
    base = _direct_metrics(groups, cap, cost, {}, default_dt=dT)

    # 1) 放宽跨类混装：按 (o, d) 聚合三类货物
    od_groups = {}
    for (o, d, cls), rows in groups.items():
        od_groups.setdefault((o, d), []).extend(rows)
    mix_cost = 0.0
    mix_trips = 0
    for (o, d), rows in od_groups.items():
        rows_sorted = sorted(rows, key=lambda x: (x[0], x[2], x[3]))
        c = 600 if int(o) == 67 else min(cap(o, cl) for cl in ("repl", "rbc", "non"))
        for _dep, _loads in policy.simulate_one_group(rows_sorted, c, dT):
            mix_cost += cost[(o, d)]
            mix_trips += 1

    # 2) 放宽小车型假设：尾车箱数 <= 0.5 * cap 时用 0.65 * trip_cost
    small_cost = 0.0
    small_used = 0
    for (o, d, cls), rows in groups.items():
        c = cap(o, cls)
        for _dep, loads in policy.simulate_one_group(rows, c, dT):
            bx = sum(x[2] for x in loads)
            if bx <= 0.5 * c:
                small_cost += cost[(o, d)] * 0.65
                small_used += 1
            else:
                small_cost += cost[(o, d)]

    # 3) 放宽同 OD 完美理想合车（箱数总和 / cap 向上取整 × trip_cost，代表等待无限大下界）
    ideal_floor = 0.0
    for (o, d, cls), rows in groups.items():
        c = cap(o, cls)
        tot_b = sum(r[1] for r in rows)
        ideal_floor += ((tot_b + c - 1) // c) * cost[(o, d)]

    df = pd.DataFrame([
        dict(scenario=f"official_direct_dt{dT}", total_cost=base["total_cost"],
             save_vs_official=0.0, save_pct=0.0, note="官方现行全部直发基准"),
        dict(scenario=f"relax_cross_class_mix_dt{dT}", total_cost=round(mix_cost, 2),
             save_vs_official=round(base["total_cost"] - mix_cost, 2),
             save_pct=round((base["total_cost"] - mix_cost) / base["total_cost"] * 100, 2),
             note="放宽约束3：允许三类混装（容量取保守最小上限）"),
        dict(scenario=f"relax_half_truck_0.65cost_dt{dT}", total_cost=round(small_cost, 2),
             save_vs_official=round(base["total_cost"] - small_cost, 2),
             save_pct=round((base["total_cost"] - small_cost) / base["total_cost"] * 100, 2),
             note=f"放宽车型：半车尾货改用0.65费率小车（触发{small_used}趟）"),
        dict(scenario="theoretical_full_load_floor_dt_inf", total_cost=round(ideal_floor, 2),
             save_vs_official=round(base["total_cost"] - ideal_floor, 2),
             save_pct=round((base["total_cost"] - ideal_floor) / base["total_cost"] * 100, 2),
             note="放宽约束1：不限时效的全月单线整车理论下界"),
    ])
    df.to_csv(os.path.join(out_dir, f"relaxed_upper_bounds_dt{dT:03d}.csv"), index=False)
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dt", type=int, default=60)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    T = load_transfer(a.test).sort_values(["m", "file", "line"], kind="mergesort")
    std, cost = load_routes(a.test)
    cap = load_capacity(a.test)
    groups = {k: list(zip(g.m, g.box_qty, g.file, g.line))
              for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])}
    alt = analyze_non_pool_and_boundaries(T, groups, cap, std, cost, a.out)
    rel = analyze_relaxed_upper_bounds(T, groups, cap, std, cost, a.out, dT=a.dt)
    print("=== 非拼车替代方案 ===")
    print(alt.to_string(index=False))
    print("\n=== 放宽约束理论空间 ===")
    print(rel.to_string(index=False))


if __name__ == "__main__":
    main()
