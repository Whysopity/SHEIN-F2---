"""数据处理与诊断 —— 补上 V2 缺失的一环。

回答题目"看懂现状"：成本花在哪？尾车从哪来，集中在哪些线路/货类/时段？
输出 diagnose.csv 和控制台摘要，供报告直接引用。
"""
import os
import sys
from collections import defaultdict

import pandas as pd


def analyze(data_dir, out_dir):
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    sys.path.insert(0, ROOT)
    from f2common import load_transfer, load_routes, load_capacity

    T = load_transfer(data_dir)
    std, cost = load_routes(data_dir)
    cap = load_capacity(data_dir)

    os.makedirs(out_dir, exist_ok=True)
    T["hour"] = T.m // 60 % 24
    T["day"] = T.m // 1440 + 1

    # 1) 总量与结构
    total_boxes = int(T.box_qty.sum())
    print(f"总箱数 {total_boxes:,}  行数 {len(T):,}  线路 {T.groupby(['origin_park_id','dest_park_id']).ngroups}")

    # 2) 按货类
    g = T.groupby("cls").box_qty.agg(["sum", "count"])
    g["占比"] = (g["sum"] / total_boxes * 100).round(2)
    print("\n【货类结构】")
    print(g.to_string())

    # 3) 线路集中度：Top 15 线路货量占比
    lines = T.groupby(["origin_park_id", "dest_park_id", "cls"]).box_qty.sum().sort_values(ascending=False)
    top15 = lines.head(15)
    print(f"\n【线路集中度】Top15 线路货量占比 {top15.sum()/total_boxes:.1%}（共 {len(lines)} 条 线路×货类）")
    print(top15.head(10).to_string())

    # 4) 时段分布：按小时
    hours = T.groupby("hour").box_qty.sum()
    print("\n【时段分布】每小时箱数（Top10）")
    print(hours.sort_values(ascending=False).head(10).to_string())

    # 5) 尾车成因诊断：在 ΔT=60 直发下，逐线路估算尾车率与浪费运力
    from dispatch import policy
    rows_list = []
    cap_cache = {}
    for (o, d, cls), grp in T.groupby(["origin_park_id", "dest_park_id", "cls"]):
        rows = sorted(zip(grp.m, grp.box_qty, grp.file, grp.line))  # 模拟要求按 m 有序
        c = cap(o, cls)
        trips = policy.simulate_one_group(rows, c, 60)
        for depart, loads in trips:
            boxes = sum(x[2] for x in loads)
            rows_list.append((o, d, cls, depart, boxes, c, boxes < c))

    D = pd.DataFrame(rows_list, columns=["origin", "dest", "cls", "depart", "boxes", "cap", "is_tail"])
    d60 = D.groupby(["origin", "dest", "cls"]).agg(
        trips=("boxes", "size"), tail_cnt=("is_tail", "sum"),
        boxes=("boxes", "sum"), cap=("cap", "first"),
    )
    d60["tail_rate"] = (d60["tail_cnt"] / d60["trips"]).round(3)
    d60["单位成本"] = [cost[(o, dd)] for o, dd, _ in d60.index]
    # 口径：尾车产生的运输费用，不等于可通过拼车节省的金额。
    d60["尾车对应运输费用"] = (d60["tail_cnt"] * d60["单位成本"]).round(0)
    d60 = d60.sort_values("尾车对应运输费用", ascending=False)
    # 口径修正：尾车"运费占比"按 trip_cost 加权计算，此前误报为车次占比
    D["trip_cost"] = [cost[(o, dd)] for o, dd in zip(D.origin, D.dest)]
    tail_cost_share = (D.loc[D.is_tail, "trip_cost"].sum() / D["trip_cost"].sum()
                       if len(D) else 0.0)
    print(f"\n【ΔT=60 尾车诊断】总车次 {len(D):,} 尾车 {D.is_tail.sum():,} "
          f"尾车率 {D.is_tail.mean():.1%}  尾车运费占比 {tail_cost_share:.1%}"
          f"（车次占比 {D.is_tail.mean():.1%}）")
    print(d60.head(15).to_string())

    d60.to_csv(os.path.join(out_dir, "diagnose.csv"))
    lines.to_csv(os.path.join(out_dir, "line_volume.csv"), header=["boxes"])

    # route_diagnosis.csv：线路业务诊断（任务书要求）
    diag = d60.reset_index().rename(columns={"index": "origin"})
    diag["vol_total"] = diag["boxes"]
    diag["vol_share"] = (diag["vol_total"] / total_boxes).round(4)
    diag["load_rate"] = (diag["boxes"] / (diag["trips"] * diag["cap"])).round(3)

    # 拼车伙伴：同目的、同类、存在 A->B 且 B->D 的合法中转
    from dispatch.rolling_match import build_shortcut
    shortcuts = build_shortcut(std, cost)
    has_partner = {(o, d, cls): bool(shortcuts.get((o, d)))
                   for o, d, cls in diag[["origin", "dest", "cls"]].itertuples(index=False)}

    def _suit(r):
        key = (r["origin"], r["dest"], r["cls"])
        partner = has_partner.get(key, False)
        if r["trips"] < 3 or r["vol_total"] <= 0:
            return "数据不足，暂时无法判断"
        if r["tail_rate"] <= 0.3 and r["load_rate"] >= 0.7:
            return "低尾车，现有运输较稳定"
        if r["tail_rate"] >= 0.6 and not partner:
            return "高尾车，但缺乏可行拼车伙伴"
        if r["tail_rate"] >= 0.6 and partner:
            return "高尾车，潜在拼车机会"
        if partner:
            return "存在拼车候选，需要验证经济性"
        return "高尾车，但缺乏可行拼车伙伴"

    diag["pooling_suitability"] = diag.apply(_suit, axis=1)
    diag["has_candidate_partner"] = [has_partner.get((o, d, c), False)
                                     for o, d, c in diag[["origin", "dest", "cls"]].itertuples(index=False)]
    diag["note"] = "尾车对应运输费用≠可节约金额；拼车价值须另验绕行/货量/时效"
    diag = diag.sort_values("尾车对应运输费用", ascending=False)
    diag.to_csv(os.path.join(out_dir, "route_diagnosis.csv"), index=False)
    return d60


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    analyze(a.test, a.out)
